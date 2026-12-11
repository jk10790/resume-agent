"""Google sign-in for the `northstar-jobs` MCP server.

The web app keeps its Google login in a browser session, which a stdio MCP
server cannot see -- so fit and tailor runs started from Claude had no way to
read the resume Google Doc. This module gives the server its own login:

* The first time a tool needs the resume, it opens Google's sign-in page in
  your default browser. After you approve, Google redirects to the same local
  callback address the web app already has registered
  (`GOOGLE_OAUTH_REDIRECT_URI`), where this module is briefly listening, so no
  Google Cloud Console change is needed.
* The resulting token is saved to `.northstar_google_token.json` in the
  project root (owner-only permissions, git-ignored) and refreshed
  automatically, so you sign in once.
* Read-only Drive/Docs scopes are the default for every path. Publishing a
  tailored draft to Google Docs needs write scopes, so it is a separate,
  explicit opt-in: `get_credentials(allow_publish=True)` (the `google_sign_in`
  tool's `allow_publish=True`) runs one more browser consent for
  `PUBLISH_SCOPES`. Nothing here ever asks for them on its own -- a caller that
  needs to publish checks `has_publish_access()` first and tells the user.
* Whether the saved login can publish is decided from the scopes Google
  actually GRANTED (recorded in the token file as `granted_scopes`), never from
  the ones requested: Google's consent page lets the user untick individual
  scopes. A token file without that field is treated as read-only.

Nothing here writes to stdout -- stdout is the MCP stdio transport.

The callback port is the web app's API port. If the web app is running when
sign-in is needed, the port is busy; stop it for the few seconds sign-in
takes, or set `NORTHSTAR_GOOGLE_REDIRECT_URI` to another URI that is also
listed under the OAuth client's Authorized redirect URIs.
"""

from __future__ import annotations

import errno
import json
import os
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from ..config import PROJECT_ROOT, settings
from ..utils.logger import logger

SCOPES = [
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/documents.readonly",
]

# The write scopes `pipelines/steps.py::save_to_google` needs: copy an existing
# resume Doc into a (found or created) subfolder of an existing Drive folder,
# then rewrite the copy through the Docs API. `drive.file` cannot do this -- it
# only sees files this app created, and both the folder and the source Doc
# predate it. These are exactly the two scopes the web app already requests
# (`storage/google_oauth.py`), so publishing here is no broader than there.
PUBLISH_SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/documents",
]

TOKEN_PATH = Path(os.environ.get("NORTHSTAR_GOOGLE_TOKEN_PATH") or (PROJECT_ROOT / ".northstar_google_token.json"))
LOGIN_TIMEOUT_SECONDS = int(os.environ.get("NORTHSTAR_GOOGLE_LOGIN_TIMEOUT", "300"))

_lock = threading.Lock()


class GoogleLoginError(RuntimeError):
    """Sign-in could not be completed; the message says what to do."""


def _redirect_uri() -> str:
    return (
        os.environ.get("NORTHSTAR_GOOGLE_REDIRECT_URI")
        or settings.google_oauth_redirect_uri
        or "http://localhost:8001/api/auth/google/callback"
    )


def _client_config(redirect_uri: str) -> dict:
    if not settings.google_oauth_client_id or not settings.google_oauth_client_secret:
        raise GoogleLoginError(
            "GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET must be set in .env "
            "(the same OAuth client the web app uses)."
        )
    return {
        "web": {
            "client_id": settings.google_oauth_client_id,
            "client_secret": settings.google_oauth_client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [redirect_uri],
        }
    }


# ---------------------------------------------------------------- token file

def _load_saved_credentials():
    from google.oauth2.credentials import Credentials

    if not TOKEN_PATH.exists():
        return None
    try:
        saved = json.loads(TOKEN_PATH.read_text())
        # Honour the scopes in the file, not the ones we asked for. Google grants
        # per OAuth client, so a client the web app already holds broader scopes
        # on returns that broader set -- pinning SCOPES here would reject our own
        # valid token on reload.
        creds = Credentials.from_authorized_user_info(saved, saved.get("scopes") or SCOPES)
        # `to_json` does not keep the granted scopes, so `_save_credentials`
        # writes them under their own key. A file without it (every login made
        # before publishing existed) has no recorded grant: read-only.
        creds._granted_scopes = list(saved.get("granted_scopes") or [])
    except Exception as exc:  # corrupt or from an older scope set
        logger.warning(f"Ignoring unreadable Google token file: {exc}")
        return None
    if creds.valid:
        return creds
    if creds.expired and creds.refresh_token:
        from google.auth.transport.requests import Request

        try:
            creds.refresh(Request())
        except Exception as exc:  # revoked, or the client secret changed
            logger.warning(f"Saved Google login could not be refreshed, signing in again: {exc}")
            return None
        _save_credentials(creds)
        return creds
    return None


def _save_credentials(creds) -> None:
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(TOKEN_PATH), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    saved = json.loads(creds.to_json())
    saved["granted_scopes"] = list(creds.granted_scopes or [])
    with os.fdopen(fd, "w") as handle:
        handle.write(json.dumps(saved))
    os.chmod(TOKEN_PATH, 0o600)


def sign_out() -> bool:
    """Forget the saved login. Returns True if there was one."""
    if TOKEN_PATH.exists():
        TOKEN_PATH.unlink()
        return True
    return False


def is_signed_in() -> bool:
    return _load_saved_credentials() is not None


def _can_publish(creds) -> bool:
    return set(PUBLISH_SCOPES) <= set(getattr(creds, "granted_scopes", None) or [])


def has_publish_access() -> bool:
    """Whether the saved login was GRANTED the write scopes. Never opens a browser."""
    with _lock:
        creds = _load_saved_credentials()
    return creds is not None and _can_publish(creds)


# ------------------------------------------------------------ browser flow

_PAGE = (
    "<!doctype html><meta charset='utf-8'><title>{title}</title>"
    "<body style='font-family:-apple-system,system-ui,sans-serif;max-width:32rem;margin:4rem auto;"
    "line-height:1.5'><h2>{title}</h2><p>{body}</p></body>"
)


def _run_browser_flow(login_hint: Optional[str] = None, scopes: Optional[list] = None):
    from google_auth_oauthlib.flow import Flow

    scopes = list(scopes or SCOPES)
    redirect_uri = _redirect_uri()
    parsed = urlparse(redirect_uri)
    if parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1"):
        raise GoogleLoginError(
            f"Redirect URI {redirect_uri!r} is not a local http address, so the MCP server "
            "cannot receive Google's reply. Set NORTHSTAR_GOOGLE_REDIRECT_URI to e.g. "
            "http://localhost:8765/oauth2callback and add it to the OAuth client's redirect URIs."
        )
    host, port, path = parsed.hostname, parsed.port or 80, parsed.path or "/"

    flow = Flow.from_client_config(_client_config(redirect_uri), scopes=scopes, redirect_uri=redirect_uri)
    state = secrets.token_urlsafe(24)
    extra = {"login_hint": login_hint} if login_hint else {}
    auth_url, _ = flow.authorization_url(
        access_type="offline", prompt="consent", include_granted_scopes="false", state=state, **extra
    )

    result: dict[str, Any] = {}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (http.server naming)
            url = urlparse(self.path)
            if url.path.rstrip("/") != path.rstrip("/"):
                self.send_response(404)
                self.end_headers()
                return
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            if query.get("state") != state:
                title, body = "Sign-in link expired", "Go back to Claude and try again."
                result.setdefault("error", "state mismatch")
            elif "error" in query:
                title, body = "Sign-in cancelled", "Nothing was saved. You can close this tab."
                result["error"] = query["error"]
            else:
                title, body = "Signed in", "Resume Agent can now read your resume. You can close this tab and go back to Claude."
                granted = set((query.get("scope") or "").split())
                if set(scopes) > set(SCOPES) and not set(scopes) <= granted:
                    body += " Publishing was NOT enabled, because write access was not ticked on Google's page."
                result["code"] = query.get("code")
            page = _PAGE.format(title=title, body=body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def log_message(self, *args):  # keep stderr quiet, never touch stdout
            pass

    try:
        server = HTTPServer((host, port), _Handler)
    except OSError as exc:
        if exc.errno in (errno.EADDRINUSE, 48, 98):
            raise GoogleLoginError(
                f"Port {port} is busy -- probably the Resume Agent web app is running. Stop it for a "
                "moment (sign-in takes a few seconds and only happens once), then try again. "
                "Or set NORTHSTAR_GOOGLE_REDIRECT_URI to another registered redirect URI."
            ) from exc
        raise

    server.timeout = 1
    try:
        opened = webbrowser.open(auth_url, new=1, autoraise=True)
        logger.info(f"Google sign-in: browser opened={opened}")
        deadline = time.monotonic() + LOGIN_TIMEOUT_SECONDS
        while not result and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()

    if "code" in result and result["code"]:
        # Google grants scopes per OAuth client, cumulatively. This module asks
        # for read-only Drive/Docs, but the web app shares the client and holds
        # broader scopes, so the token response comes back carrying those -- and
        # oauthlib treats any difference from what we requested as an error
        # ("Scope has changed from ... to ..."). That would fail the exchange
        # after the user had already approved in the browser. Relaxing the check
        # does not widen what we are granted; it only stops the library
        # rejecting a response that is wider than we asked for.
        os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
        flow.fetch_token(code=result["code"])
        return flow.credentials
    if "error" in result:
        raise GoogleLoginError(f"Google sign-in did not complete ({result['error']}).")
    raise GoogleLoginError(
        f"No sign-in within {LOGIN_TIMEOUT_SECONDS // 60} minutes. If no browser window opened, "
        f"open this link yourself and try again right after: {auth_url}"
    )


# ------------------------------------------------------------ public API

def get_credentials(interactive: bool = True, login_hint: Optional[str] = None, allow_publish: bool = False):
    """Saved credentials, or (if `interactive`) a fresh browser sign-in.

    `allow_publish=True` guarantees the returned login holds the write scopes:
    an already publish-enabled login is returned as is, otherwise one browser
    consent for `PUBLISH_SCOPES` runs. The new token replaces the saved one only
    after Google confirms it granted all of them -- a cancelled, failed, or
    partly-unticked upgrade raises and leaves the existing token untouched.
    """
    with _lock:
        creds = _load_saved_credentials()
        if allow_publish:
            if creds and _can_publish(creds):
                return creds
            if not interactive:
                return None
            upgraded = _run_browser_flow(login_hint=login_hint, scopes=PUBLISH_SCOPES)
            if not _can_publish(upgraded):
                raise GoogleLoginError(
                    "Publishing is not enabled: Google did not grant write access to Drive and Docs "
                    "(it can be unticked on the consent page). Your existing read-only login is unchanged. "
                    "Call google_sign_in(allow_publish=True) again and leave write access ticked."
                )
            _save_credentials(upgraded)
            logger.info("Google sign-in for northstar-jobs saved with publish scopes")
            return upgraded
        if creds or not interactive:
            return creds
        creds = _run_browser_flow(login_hint=login_hint)
        _save_credentials(creds)
        logger.info("Google sign-in for northstar-jobs saved")
        return creds


def get_google_services(
    interactive: bool = True, login_hint: Optional[str] = None, allow_publish: bool = False
) -> Optional[Tuple[Any, Any]]:
    """`(drive_service, docs_service)`, the shape the resume loaders expect."""
    creds = get_credentials(interactive=interactive, login_hint=login_hint, allow_publish=allow_publish)
    if not creds:
        return None
    from googleapiclient.discovery import build

    drive = build("drive", "v3", credentials=creds, cache_discovery=False)
    docs = build("docs", "v1", credentials=creds, cache_discovery=False)
    return drive, docs
