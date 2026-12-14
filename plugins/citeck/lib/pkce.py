"""OIDC Authorization Code Flow with PKCE.

Launches a local HTTP server, opens the browser for Keycloak login,
receives the authorization code via callback, and exchanges it for tokens.
No password is ever stored — only tokens.
"""
import base64
import hashlib
import html
import http.server
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

from .auth import AuthError

CALLBACK_PATH = "/callback"
# offline_access yields a refresh token that survives the SSO session
# (Keycloak offline-session policy, 30 days idle by default)
DEFAULT_SCOPE = "openid offline_access"
FALLBACK_SCOPE = "openid"


class InvalidScopeError(AuthError):
    """Keycloak rejected the requested scope (error=invalid_scope)."""


def generate_pkce_pair():
    """Generate PKCE code_verifier and code_challenge (S256).

    Returns (code_verifier, code_challenge).
    """
    code_verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return code_verifier, code_challenge


def generate_state():
    """Generate a random state parameter for CSRF protection."""
    return secrets.token_urlsafe(32)


def _build_authorization_url(auth_endpoint, client_id, redirect_uri,
                              state, code_challenge, scope="openid"):
    """Build the authorization endpoint URL."""
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "scope": scope,
    }
    return auth_endpoint + "?" + urllib.parse.urlencode(params)


def _exchange_code(token_endpoint, code, redirect_uri, client_id, code_verifier):
    """Exchange authorization code for tokens.

    Returns dict with access_token, refresh_token, access_expires_at, refresh_expires_at.
    """
    params = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": code_verifier,
    }
    data = urllib.parse.urlencode(params).encode("utf-8")
    req = urllib.request.Request(
        token_endpoint,
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    now = time.time()
    # Keycloak reports refresh_expires_in=0 for offline tokens ("never expires")
    refresh_expires_in = result.get("refresh_expires_in", 1800)
    return {
        "access_token": result["access_token"],
        "refresh_token": result.get("refresh_token"),
        "access_expires_at": now + result.get("expires_in", 300),
        "refresh_expires_at": (None if refresh_expires_in == 0
                               else now + refresh_expires_in),
    }


SUCCESS_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Citeck ECOS</title></head>
<body style="font-family:sans-serif;text-align:center;padding:60px">
<h2>Authentication successful</h2>
<p>You can close this tab and return to the terminal.</p>
</body></html>"""

ERROR_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Citeck ECOS</title></head>
<body style="font-family:sans-serif;text-align:center;padding:60px">
<h2>Authentication failed</h2>
<p>{error}</p>
</body></html>"""


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    """Handles the OAuth callback from Keycloak."""

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        login_path = getattr(self.server, "login_path", None)
        if login_path is not None and parsed.path == login_path and not parsed.query:
            self.send_response(302)
            self.send_header("Location", self.server.authorization_url)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if parsed.path != CALLBACK_PATH:
            self.send_error(404)
            return

        params = urllib.parse.parse_qs(parsed.query)
        expected_state = getattr(self.server, "expected_state", None)
        if expected_state is not None and (
            len(params.get("state", [])) != 1
            or not secrets.compare_digest(params["state"][0].encode("utf-8"), expected_state.encode("utf-8"))
            or len(params.get("code", [])) > 1
            or len(params.get("error", [])) > 1
            or ("code" in params and "error" in params)
        ):
            self._send_html(400, ERROR_HTML.format(error="Invalid authorization response"))
            return
        error = params.get("error", [None])[0]
        if error:
            error_desc = params.get("error_description", [error])[0]
            self.server.callback_result = {"error": error_desc, "error_code": error}
            self._send_html(400, ERROR_HTML.format(error=html.escape(error_desc)))
            return

        code = params.get("code", [None])[0]
        state = params.get("state", [None])[0]

        if not code or not state:
            self.server.callback_result = {"error": "Missing code or state parameter"}
            self._send_html(400, ERROR_HTML.format(error="Missing code or state"))
            return

        self.server.callback_result = {"code": code, "state": state}
        self._send_html(200, SUCCESS_HTML)

    def _send_html(self, status, html):
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass  # Suppress server logs


class CallbackServer:
    """HTTP callback receiver; optionally use a fixed port for VM forwarding.

    CITECK_PKCE_CALLBACK_PORT defaults to 0 (an available ephemeral port).
    CITECK_PKCE_CALLBACK_HOST defaults to loopback; 0.0.0.0 is opt-in for
    trusted VM networks. Neither setting changes the loopback redirect host.
    """

    def __init__(self):
        # Fixed ports allow host-to-VM forwarding. The advertised redirect always
        # remains loopback on the browser's machine, independent of the bind host.
        host = os.environ.get("CITECK_PKCE_CALLBACK_HOST", "127.0.0.1")
        if host not in ("127.0.0.1", "0.0.0.0"):
            raise AuthError(
                "CITECK_PKCE_CALLBACK_HOST must be 127.0.0.1 or 0.0.0.0"
            )
        raw_port = os.environ.get("CITECK_PKCE_CALLBACK_PORT", "0")
        try:
            port = int(raw_port)
        except ValueError:
            raise AuthError("CITECK_PKCE_CALLBACK_PORT must be an integer from 0 to 65535") from None
        if not 0 <= port <= 65535:
            raise AuthError("CITECK_PKCE_CALLBACK_PORT must be an integer from 0 to 65535")
        try:
            self._server = http.server.HTTPServer((host, port), _CallbackHandler)
        except OSError as exc:
            raise AuthError(
                f"Cannot bind PKCE callback on {host}:{port}. "
                "Check that the address is available and the port is not in use. "
                "No alternative port was selected."
            ) from exc
        self._server.callback_result = None

    def set_authorization_url(self, url):
        """Expose an unguessable short link so terminal wrapping cannot alter PKCE.

        The redirect target is fixed by this process, never supplied by a request.
        """
        self._server.authorization_url = url
        self._server.login_path = "/login/" + secrets.token_urlsafe(16)
        return f"http://127.0.0.1:{self.port}{self._server.login_path}"

    def set_expected_state(self, state):
        self._server.expected_state = state

    @property
    def port(self):
        return self._server.server_address[1]

    def wait_for_callback(self, timeout=120):
        """Block until callback received or timeout.

        Returns dict with 'code' and 'state', or dict with 'error'.
        Raises AuthError on timeout.
        """
        self._server.timeout = 1
        deadline = time.time() + timeout
        while self._server.callback_result is None:
            if time.time() >= deadline:
                raise AuthError(
                    f"Timed out waiting for browser callback ({timeout}s). "
                    "Please try again."
                )
            self._server.handle_request()
        return self._server.callback_result

    def shutdown(self):
        self._server.server_close()


def authorize(token_endpoint, auth_endpoint, client_id, timeout=120,
              scope=DEFAULT_SCOPE):
    """Run the full PKCE authorization flow.

    Requests offline_access by default for a long-lived refresh token.
    If the client is not allowed that scope (invalid_scope callback),
    retries once with plain "openid".

    Args:
        token_endpoint: OIDC token endpoint URL
        auth_endpoint: OIDC authorization endpoint URL
        client_id: OIDC client ID
        timeout: Seconds to wait for browser callback
        scope: OAuth scope to request

    Returns dict with access_token, refresh_token, access_expires_at, refresh_expires_at.
    Raises AuthError on failure.
    """
    try:
        return _authorize_once(token_endpoint, auth_endpoint, client_id,
                               timeout, scope)
    except InvalidScopeError:
        if scope == FALLBACK_SCOPE:
            raise
        print(f"Scope '{scope}' rejected, retrying with '{FALLBACK_SCOPE}'...",
              file=sys.stderr)
        return _authorize_once(token_endpoint, auth_endpoint, client_id,
                               timeout, FALLBACK_SCOPE)


def _authorize_once(token_endpoint, auth_endpoint, client_id, timeout, scope):
    """Single PKCE flow attempt.

    1. Start local callback server
    2. Show the login link and optionally open a browser
    3. Wait for callback with auth code
    4. Exchange code for tokens
    """
    code_verifier, code_challenge = generate_pkce_pair()
    state = generate_state()

    server = CallbackServer()
    server.set_expected_state(state)
    try:
        redirect_uri = f"http://127.0.0.1:{server.port}{CALLBACK_PATH}"
        auth_url = _build_authorization_url(
            auth_endpoint, client_id, redirect_uri, state, code_challenge,
            scope=scope,
        )

        # Display a short local link, not a long OAuth URL susceptible to spaces
        # inserted when users copy wrapped terminal notifications.
        login_url = server.set_authorization_url(auth_url)
        if os.environ.get("CITECK_PKCE_PROGRESS_JSON") == "1":
            print(json.dumps({"event": "authorization_url", "url": login_url}),
                  file=sys.stderr, flush=True)
        else:
            print(f"\nOpen this URL in your browser to log in:\n\n  {login_url}\n",
                  file=sys.stderr, flush=True)
            # In JSON progress mode the client shows the link for the host browser.
            # A guest text-mode browser could pollute the script's JSON stdout.
            try:
                webbrowser.open(auth_url)
            except Exception:
                pass  # Browser open is best-effort; URL is printed above

        result = server.wait_for_callback(timeout)
    finally:
        server.shutdown()

    if "error" in result:
        if result.get("error_code") == "invalid_scope":
            raise InvalidScopeError(f"Authorization failed: {result['error']}")
        raise AuthError(f"Authorization failed: {result['error']}")

    if result.get("state") != state:
        raise AuthError("State parameter mismatch — possible CSRF attack.")

    try:
        return _exchange_code(
            token_endpoint, result["code"], redirect_uri, client_id, code_verifier,
        )
    except urllib.error.HTTPError as e:
        raise AuthError(f"Token exchange failed: HTTP {e.code}") from e
    except KeyError as e:
        raise AuthError(f"Unexpected token response: missing field {e}") from e
