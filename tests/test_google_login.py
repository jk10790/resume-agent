"""Tests for the MCP server's own Google sign-in (resume_agent/agent/google_login.py)."""

from __future__ import annotations

import socket
import threading
import time
import urllib.request
from urllib.parse import parse_qs, urlparse

import pytest

from resume_agent.agent import google_login


def _naive_utc_in(**delta):
    """google-auth compares ``Credentials.expiry`` to a naive-UTC clock, so an
    aware value would raise TypeError. Compute aware, then drop the tzinfo."""
    import datetime as dt

    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(**delta)).replace(tzinfo=None)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def local_redirect(monkeypatch):
    port = _free_port()
    uri = f"http://localhost:{port}/api/auth/google/callback"
    monkeypatch.setenv("NORTHSTAR_GOOGLE_REDIRECT_URI", uri)
    monkeypatch.setattr(google_login.settings, "google_oauth_client_id", "cid.apps.googleusercontent.com")
    monkeypatch.setattr(google_login.settings, "google_oauth_client_secret", "secret")
    return uri


def _fake_browser(monkeypatch, respond):
    """Replace webbrowser.open: parse the auth URL and hit the redirect like Google would."""
    seen = {}

    def fake_open(url, *a, **k):
        q = {k2: v[0] for k2, v in parse_qs(urlparse(url).query).items()}
        seen.update(q)

        def hit():
            time.sleep(0.2)
            urllib.request.urlopen(respond(q), timeout=5).read()

        threading.Thread(target=hit, daemon=True).start()
        return True

    monkeypatch.setattr(google_login.webbrowser, "open", fake_open)
    return seen


def test_browser_flow_exchanges_code(monkeypatch, local_redirect):
    seen = _fake_browser(monkeypatch, lambda q: f"{q['redirect_uri']}?state={q['state']}&code=abc123")
    exchanged = {}

    from google_auth_oauthlib.flow import Flow

    def fake_fetch(self, **kwargs):
        exchanged.update(kwargs)

    monkeypatch.setattr(Flow, "fetch_token", fake_fetch)
    monkeypatch.setattr(Flow, "credentials", property(lambda self: "CREDS"))

    assert google_login._run_browser_flow(login_hint="me@example.com") == "CREDS"
    assert exchanged == {"code": "abc123"}
    assert seen["redirect_uri"] == local_redirect
    assert seen["login_hint"] == "me@example.com"
    assert seen["access_type"] == "offline"
    assert set(seen["scope"].split()) == set(google_login.SCOPES)


def test_browser_flow_rejects_wrong_state(monkeypatch, local_redirect):
    monkeypatch.setattr(google_login, "LOGIN_TIMEOUT_SECONDS", 5)
    _fake_browser(monkeypatch, lambda q: f"{q['redirect_uri']}?state=forged&code=abc123")
    with pytest.raises(google_login.GoogleLoginError, match="state mismatch"):
        google_login._run_browser_flow()


def test_browser_flow_reports_cancel(monkeypatch, local_redirect):
    _fake_browser(monkeypatch, lambda q: f"{q['redirect_uri']}?state={q['state']}&error=access_denied")
    with pytest.raises(google_login.GoogleLoginError, match="access_denied"):
        google_login._run_browser_flow()


def test_busy_port_gives_actionable_error(monkeypatch, local_redirect):
    port = urlparse(local_redirect).port
    blocker = socket.socket()
    blocker.bind(("localhost", port))
    blocker.listen()
    try:
        with pytest.raises(google_login.GoogleLoginError, match="busy"):
            google_login._run_browser_flow()
    finally:
        blocker.close()


def test_non_local_redirect_refused(monkeypatch, local_redirect):
    monkeypatch.setenv("NORTHSTAR_GOOGLE_REDIRECT_URI", "https://example.com/cb")
    with pytest.raises(google_login.GoogleLoginError, match="not a local"):
        google_login._run_browser_flow()


def test_token_saved_owner_only_and_reloaded(tmp_path, monkeypatch):
    from google.oauth2.credentials import Credentials

    path = tmp_path / "tok.json"
    monkeypatch.setattr(google_login, "TOKEN_PATH", path)
    import datetime as dt

    creds = Credentials(token="t", refresh_token="r", expiry=_naive_utc_in(hours=1), token_uri="https://oauth2.googleapis.com/token",
                        client_id="c", client_secret="s", scopes=google_login.SCOPES)
    google_login._save_credentials(creds)
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    loaded = google_login._load_saved_credentials()
    assert loaded is not None and loaded.token == "t"
    assert google_login.sign_out() is True
    assert google_login.sign_out() is False


def test_mcp_tools_route_login_failure_to_readable_message(monkeypatch):
    from resume_agent.agent import mcp_discovery as m
    from resume_agent.services.resume_source import ResumeUnavailable

    def boom(*a, **k):
        raise google_login.GoogleLoginError("Port 8001 is busy")

    monkeypatch.setattr(google_login, "get_google_services", boom)
    monkeypatch.setattr(m, "get_db_connection", lambda: type("C", (), {"execute": lambda *a: type("R", (), {"fetchone": lambda self: None})()})())
    with pytest.raises(ResumeUnavailable, match="Google sign-in needed.*busy"):
        m._google_services(1)


def test_google_sign_in_tool_registered():
    import asyncio

    from resume_agent.agent import mcp_discovery as m

    names = {t.name for t in asyncio.run(m.mcp.list_tools())}
    assert "google_sign_in" in names
    # 36 = 34 + tailor_draft + tailor_publish: the tailoring workflow now
    # finishes in chat (show draft, user approves, publish to Google Docs)
    # because the web page for a run shows only its status. 34 = 32 + brief_compile_prepare + brief_compile_record. 32 was 31 +
    # brief_propose_edit_record, the phase-2 half added when brief_propose_edit
    # became a prepare/record pair so the three-dismissal threshold is enforced
    # on the agent path. The two compile tools close a hole where a brief
    # authored through MCP was never compiled, so brief_accept activated a
    # brief with no rules and discover_search filtered nothing; brief_accept
    # now refuses an uncompiled version. Hardcoded on purpose: a silent change
    # in the tool surface should fail loudly here.
    assert len(names) == 36


def test_mcp_main_moves_stdout_logging_to_stderr(monkeypatch):
    import logging
    import sys

    from resume_agent.agent import mcp_discovery as m
    from resume_agent.utils.logger import logger as project_logger

    handlers = [h for h in project_logger.logger.handlers if isinstance(h, logging.StreamHandler)
                and not isinstance(h, logging.FileHandler)]
    monkeypatch.setattr(m.mcp, "run", lambda *a, **k: None)
    originals = [h.stream for h in handlers]
    try:
        for h in handlers:  # as at real start-up: handlers point at the live stdout
            h.setStream(sys.stdout)
        m.main()
        assert handlers and all(h.stream is sys.stderr for h in handlers)
    finally:
        for h, s in zip(handlers, originals):
            h.setStream(s)


def test_token_exchange_survives_googles_broader_granted_scopes(monkeypatch, local_redirect):
    """The web app shares this OAuth client and holds wider scopes.

    Google grants per client, cumulatively, so the token response carries those
    wider scopes. oauthlib treats any difference from the request as an error,
    which would fail the exchange *after* the user had already approved in the
    browser.
    """
    import json as _json

    from oauthlib.oauth2.rfc6749.parameters import parse_token_response

    monkeypatch.delenv("OAUTHLIB_RELAX_TOKEN_SCOPE", raising=False)

    granted = (
        "https://www.googleapis.com/auth/drive "
        "https://www.googleapis.com/auth/documents "
        "https://www.googleapis.com/auth/userinfo.email openid"
    )
    body = _json.dumps(
        {"access_token": "a", "refresh_token": "r", "token_type": "Bearer",
         "expires_in": 3599, "scope": granted}
    )

    # Without the relaxation this is what the real exchange hits.
    with pytest.raises(Warning, match="Scope has changed"):
        parse_token_response(body, scope=google_login.SCOPES)

    seen = _fake_browser(monkeypatch, lambda q: f"{q['redirect_uri']}?state={q['state']}&code=abc123")
    from google_auth_oauthlib.flow import Flow

    parsed = {}

    def fake_fetch(self, **kwargs):
        # Same parse the real fetch_token performs, under whatever env we set.
        parsed["token"] = parse_token_response(body, scope=google_login.SCOPES)

    monkeypatch.setattr(Flow, "fetch_token", fake_fetch)
    monkeypatch.setattr(Flow, "credentials", property(lambda self: "CREDS"))

    assert google_login._run_browser_flow() == "CREDS"
    assert set(parsed["token"]["scope"]) == set(granted.split())


def test_saved_token_reloads_with_its_own_scopes(tmp_path, monkeypatch):
    """A token saved with the broader granted scopes must reload, not be rejected."""
    import datetime as dt
    import json as _json

    path = tmp_path / "tok.json"
    monkeypatch.setattr(google_login, "TOKEN_PATH", path)
    wider = google_login.SCOPES + ["https://www.googleapis.com/auth/drive", "openid"]
    path.write_text(
        _json.dumps(
            {"token": "t", "refresh_token": "r", "token_uri": "https://oauth2.googleapis.com/token",
             "client_id": "c", "client_secret": "s", "scopes": wider,
             "expiry": _naive_utc_in(hours=1).isoformat() + "Z"}
        )
    )

    loaded = google_login._load_saved_credentials()

    assert loaded is not None and loaded.token == "t"
    assert set(loaded.scopes) == set(wider)


# --------------------------------------------------------------- publish scopes
#
# Read-only is the default everywhere; write scopes are a separate opt-in, and
# "can publish" is decided from what Google GRANTED, not what was requested.

WRITE = list(google_login.PUBLISH_SCOPES)


def _creds(granted, requested=None, *, expired=False):
    from google.oauth2.credentials import Credentials

    return Credentials(
        token="t", refresh_token="r", token_uri="https://oauth2.googleapis.com/token",
        client_id="c", client_secret="s", scopes=requested or granted, granted_scopes=granted,
        expiry=_naive_utc_in(hours=-1 if expired else 1),
    )


@pytest.fixture
def token_path(tmp_path, monkeypatch):
    path = tmp_path / "tok.json"
    monkeypatch.setattr(google_login, "TOKEN_PATH", path)
    return path


def test_publish_scopes_are_the_two_the_web_app_requests():
    from resume_agent.storage import google_oauth

    assert set(google_login.PUBLISH_SCOPES) == {
        "https://www.googleapis.com/auth/drive",
        "https://www.googleapis.com/auth/documents",
    }
    assert set(google_login.PUBLISH_SCOPES) <= set(google_oauth.SCOPES)
    assert not set(google_login.SCOPES) & set(google_login.PUBLISH_SCOPES)


def test_granted_scopes_not_requested_scopes_decide_publish_access(token_path):
    # Requested write, but the user unticked Drive on Google's page: not enabled.
    google_login._save_credentials(_creds(granted=[WRITE[1]], requested=WRITE))
    assert google_login.has_publish_access() is False
    google_login._save_credentials(_creds(granted=WRITE))
    assert google_login.has_publish_access() is True
    assert google_login.get_credentials(interactive=False) is not None  # read-only tools still work


def test_an_old_token_file_with_no_granted_scopes_counts_as_read_only(token_path):
    import json as _json

    token_path.write_text(_json.dumps(
        {"token": "t", "refresh_token": "r", "client_id": "c", "client_secret": "s",
         "scopes": WRITE, "expiry": _naive_utc_in(hours=1).isoformat() + "Z"}
    ))
    assert google_login.has_publish_access() is False


def test_no_saved_login_is_not_publish_enabled(token_path):
    assert google_login.has_publish_access() is False


def test_default_sign_in_requests_read_only_and_publish_requests_write(token_path, monkeypatch):
    asked = []

    def fake_flow(login_hint=None, scopes=None):
        asked.append(scopes)
        return _creds(granted=scopes or google_login.SCOPES)

    monkeypatch.setattr(google_login, "_run_browser_flow", fake_flow)
    google_login.get_credentials()
    assert asked == [None]  # default path: the flow's own read-only SCOPES
    token_path.unlink()
    google_login.get_credentials(allow_publish=True)
    assert asked[-1] == WRITE
    assert google_login.has_publish_access() is True


def test_cancelled_upgrade_keeps_the_existing_read_only_token(token_path, monkeypatch):
    google_login._save_credentials(_creds(granted=google_login.SCOPES))
    before = token_path.read_bytes()

    def cancelled(**kwargs):
        raise google_login.GoogleLoginError("Google sign-in did not complete (access_denied).")

    monkeypatch.setattr(google_login, "_run_browser_flow", cancelled)
    with pytest.raises(google_login.GoogleLoginError, match="access_denied"):
        google_login.get_credentials(allow_publish=True)
    assert token_path.read_bytes() == before
    assert google_login.has_publish_access() is False and google_login.is_signed_in()


def test_unticked_write_access_reports_publishing_not_enabled_and_keeps_old_token(token_path, monkeypatch):
    google_login._save_credentials(_creds(granted=google_login.SCOPES))
    before = token_path.read_bytes()
    monkeypatch.setattr(google_login, "_run_browser_flow", lambda **k: _creds(granted=[WRITE[1]], requested=WRITE))
    with pytest.raises(google_login.GoogleLoginError, match="Publishing is not enabled"):
        google_login.get_credentials(allow_publish=True)
    assert token_path.read_bytes() == before


def test_an_already_publish_enabled_login_is_not_asked_again(token_path, monkeypatch):
    google_login._save_credentials(_creds(granted=WRITE))
    monkeypatch.setattr(google_login, "_run_browser_flow", lambda **k: pytest.fail("browser flow ran"))
    assert google_login.get_credentials(allow_publish=True) is not None


def test_token_refresh_keeps_the_granted_scopes(token_path, monkeypatch):
    from google.oauth2.credentials import Credentials

    google_login._save_credentials(_creds(granted=WRITE, expired=True))

    def fake_refresh(self, request):
        self.token = "refreshed"
        self.expiry = _naive_utc_in(hours=1)  # Google's reply carried no `scope`

    monkeypatch.setattr(Credentials, "refresh", fake_refresh)
    refreshed = google_login._load_saved_credentials()
    assert refreshed.token == "refreshed"
    import json as _json

    assert set(_json.loads(token_path.read_text())["granted_scopes"]) == set(WRITE)  # the refresh rewrote the file
    assert google_login.has_publish_access() is True


def test_browser_consent_for_publish_asks_for_the_write_scopes(monkeypatch, local_redirect):
    seen = _fake_browser(monkeypatch, lambda q: f"{q['redirect_uri']}?state={q['state']}&code=abc123")
    from google_auth_oauthlib.flow import Flow

    monkeypatch.setattr(Flow, "fetch_token", lambda self, **k: None)
    monkeypatch.setattr(Flow, "credentials", property(lambda self: "CREDS"))
    google_login._run_browser_flow(scopes=google_login.PUBLISH_SCOPES)
    assert set(seen["scope"].split()) == set(google_login.PUBLISH_SCOPES)


def test_google_sign_in_tool_allow_publish_routes_to_the_opt_in(monkeypatch, token_path):
    from resume_agent.agent import mcp_discovery as m

    monkeypatch.setattr(m, "resolve_user_id", lambda: 1)
    monkeypatch.setattr(m, "get_db_connection", lambda: type("C", (), {"execute": lambda *a: type("R", (), {"fetchone": lambda self: None})()})())
    seen = []
    monkeypatch.setattr(google_login, "get_google_services", lambda **k: seen.append(k) or ("d", "s"))
    assert "publishing enabled" in m.google_sign_in(allow_publish=True)
    assert seen[-1]["allow_publish"] is True
    m.google_sign_in()
    assert "allow_publish" not in seen[-1]  # the default path never asks for write scopes
