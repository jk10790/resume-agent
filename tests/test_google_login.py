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
    # 34 = 32 + brief_compile_prepare + brief_compile_record. 32 was 31 +
    # brief_propose_edit_record, the phase-2 half added when brief_propose_edit
    # became a prepare/record pair so the three-dismissal threshold is enforced
    # on the agent path. The two compile tools close a hole where a brief
    # authored through MCP was never compiled, so brief_accept activated a
    # brief with no rules and discover_search filtered nothing; brief_accept
    # now refuses an uncompiled version. Hardcoded on purpose: a silent change
    # in the tool surface should fail loudly here.
    assert len(names) == 34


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
