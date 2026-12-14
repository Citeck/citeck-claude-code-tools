"""Tests for plugins/citeck/lib/pkce.py"""
import base64
import hashlib
import http.client
import json
import os
import sys
import threading
import time
import unittest
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib.auth import AuthError
from lib.pkce import (
    generate_pkce_pair,
    generate_state,
    _build_authorization_url,
    _exchange_code,
    authorize,
    CallbackServer,
    InvalidScopeError,
    DEFAULT_SCOPE,
    FALLBACK_SCOPE,
)

TOKEN_ENDPOINT = "https://eis.example.com/auth/realms/TestRealm/protocol/openid-connect/token"
AUTH_ENDPOINT = "https://eis.example.com/auth/realms/TestRealm/protocol/openid-connect/auth"


class TestGeneratePkcePair(unittest.TestCase):
    def test_verifier_length(self):
        verifier, _ = generate_pkce_pair()
        self.assertGreaterEqual(len(verifier), 43)

    def test_challenge_is_s256_of_verifier(self):
        verifier, challenge = generate_pkce_pair()
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        expected = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        self.assertEqual(challenge, expected)

    def test_uniqueness(self):
        pair1 = generate_pkce_pair()
        pair2 = generate_pkce_pair()
        self.assertNotEqual(pair1[0], pair2[0])
        self.assertNotEqual(pair1[1], pair2[1])

    def test_rfc7636_s256(self):
        """Verify S256 computation matches the algorithm from RFC 7636."""
        verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        self.assertEqual(challenge, "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")


class TestGenerateState(unittest.TestCase):
    def test_non_empty(self):
        state = generate_state()
        self.assertTrue(len(state) > 0)

    def test_uniqueness(self):
        self.assertNotEqual(generate_state(), generate_state())


class TestBuildAuthorizationUrl(unittest.TestCase):
    def test_url_structure(self):
        url = _build_authorization_url(
            AUTH_ENDPOINT, "nginx",
            "http://127.0.0.1:8080/callback",
            "mystate", "mychallenge",
        )
        self.assertTrue(url.startswith(AUTH_ENDPOINT + "?"))
        self.assertIn("response_type=code", url)
        self.assertIn("client_id=nginx", url)
        self.assertIn("state=mystate", url)
        self.assertIn("code_challenge=mychallenge", url)
        self.assertIn("code_challenge_method=S256", url)
        self.assertIn("scope=openid", url)


class TestExchangeCode(unittest.TestCase):
    @patch("lib.pkce.urllib.request.urlopen")
    def test_sends_correct_params(self, mock_urlopen):
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "access_token": "at",
            "refresh_token": "rt",
            "expires_in": 300,
            "refresh_expires_in": 1800,
        }).encode()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = mock_resp

        result = _exchange_code(
            TOKEN_ENDPOINT, "mycode",
            "http://127.0.0.1:8080/callback", "nginx", "myverifier",
        )
        self.assertEqual(result["access_token"], "at")
        self.assertEqual(result["refresh_token"], "rt")
        self.assertIn("access_expires_at", result)
        self.assertIn("refresh_expires_at", result)

        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.full_url, TOKEN_ENDPOINT)
        body = req.data.decode()
        self.assertIn("grant_type=authorization_code", body)
        self.assertIn("code=mycode", body)
        self.assertIn("code_verifier=myverifier", body)
        self.assertIn("client_id=nginx", body)

    @patch("lib.pkce.urllib.request.urlopen")
    def test_offline_token_never_expires(self, mock_urlopen):
        """Keycloak reports refresh_expires_in=0 for offline tokens."""
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "access_token": "at",
            "refresh_token": "offline-rt",
            "expires_in": 300,
            "refresh_expires_in": 0,
        }).encode()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = mock_resp

        result = _exchange_code(
            TOKEN_ENDPOINT, "mycode",
            "http://127.0.0.1:8080/callback", "nginx", "myverifier",
        )
        self.assertIsNone(result["refresh_expires_at"])


class TestCallbackServer(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CITECK_PKCE_CALLBACK_HOST", None)
        os.environ.pop("CITECK_PKCE_CALLBACK_PORT", None)

    def test_explicit_port_and_guest_bind(self):
        with patch.dict(os.environ, {
            "CITECK_PKCE_CALLBACK_HOST": "0.0.0.0",
            "CITECK_PKCE_CALLBACK_PORT": "19433",
        }), patch("lib.pkce.http.server.HTTPServer") as http_server:
            server = CallbackServer()
            http_server.assert_called_once_with(("0.0.0.0", 19433), unittest.mock.ANY)
            server.shutdown()

    def test_invalid_config_does_not_bind(self):
        for name, value in (
            ("CITECK_PKCE_CALLBACK_PORT", "not-a-port"),
            ("CITECK_PKCE_CALLBACK_PORT", "-1"),
            ("CITECK_PKCE_CALLBACK_PORT", "65536"),
            ("CITECK_PKCE_CALLBACK_HOST", "example.com"),
        ):
            with self.subTest(name=name, value=value), patch.dict(os.environ, {name: value}), \
                    patch("lib.pkce.http.server.HTTPServer") as http_server:
                with self.assertRaises(AuthError):
                    CallbackServer()
                http_server.assert_not_called()

    def test_occupied_port_does_not_fall_back(self):
        occupied = CallbackServer()
        try:
            with patch.dict(os.environ, {"CITECK_PKCE_CALLBACK_PORT": str(occupied.port)}):
                with self.assertRaisesRegex(AuthError, "No alternative port"):
                    CallbackServer()
        finally:
            occupied.shutdown()

    def test_port_assigned(self):
        server = CallbackServer()
        try:
            self.assertGreater(server.port, 0)
        finally:
            server.shutdown()

    def test_receives_callback(self):
        server = CallbackServer()
        try:
            port = server.port

            def send_callback():
                time.sleep(0.2)
                conn = http.client.HTTPConnection("127.0.0.1", port)
                conn.request("GET", "/callback?code=abc&state=xyz")
                conn.getresponse()
                conn.close()

            t = threading.Thread(target=send_callback)
            t.start()

            result = server.wait_for_callback(timeout=5)
            t.join()
            self.assertEqual(result["code"], "abc")
            self.assertEqual(result["state"], "xyz")
        finally:
            server.shutdown()

    def test_receives_error_callback(self):
        server = CallbackServer()
        try:
            port = server.port

            def send_callback():
                time.sleep(0.2)
                conn = http.client.HTTPConnection("127.0.0.1", port)
                conn.request("GET", "/callback?error=access_denied&error_description=User+denied")
                conn.getresponse()
                conn.close()

            t = threading.Thread(target=send_callback)
            t.start()

            result = server.wait_for_callback(timeout=5)
            t.join()
            self.assertIn("error", result)
            self.assertIn("denied", result["error"])
            self.assertEqual(result["error_code"], "access_denied")
        finally:
            server.shutdown()

    def test_wrong_error_state_does_not_end_attempt(self):
        server = CallbackServer()
        server.set_expected_state("expected")
        responses = []

        def callbacks():
            for path in (
                "/callback?error=invalid_scope&state=wrong",
                "/callback?code=abc&state=%D0%BD%D0%B5%D1%82",
                "/callback?code=abc&state=expected",
            ):
                conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=3)
                conn.request("GET", path)
                response = conn.getresponse()
                responses.append(response.status)
                response.read()
                conn.close()

        thread = threading.Thread(target=callbacks)
        try:
            thread.start()
            result = server.wait_for_callback(timeout=5)
            thread.join(timeout=5)
            self.assertEqual(responses, [400, 400, 200])
            self.assertEqual(result["code"], "abc")
        finally:
            server.shutdown()

    def test_short_login_link_preserves_authorization_url(self):
        server = CallbackServer()
        server.set_expected_state("expected")
        _, challenge = generate_pkce_pair()
        auth_url = _build_authorization_url(
            AUTH_ENDPOINT, "citeck-ai-agent",
            f"http://127.0.0.1:{server.port}/callback", "expected", challenge,
            scope=DEFAULT_SCOPE,
        )
        login_url = server.set_authorization_url(auth_url)
        from urllib.parse import urlsplit
        path = urlsplit(login_url).path
        responses = []

        def browser():
            try:
                # Unrelated requests must neither reveal the target nor end login.
                for request_path in ("/login/wrong", path + "?url=https://evil.invalid", path,
                                     "/callback?code=abc&state=expected"):
                    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=3)
                    try:
                        conn.request("GET", request_path)
                        response = conn.getresponse()
                        responses.append((response.status, dict(response.getheaders())))
                        response.read()
                    finally:
                        conn.close()
            except Exception as exc:
                responses.append(exc)

        thread = threading.Thread(target=browser)
        try:
            self.assertLess(len(login_url), 65)
            self.assertNotIn("code_challenge", login_url)
            thread.start()
            result = server.wait_for_callback(timeout=5)
            thread.join(timeout=5)
            self.assertEqual([r[0] for r in responses], [404, 404, 302, 200])
            headers = responses[2][1]
            self.assertEqual(headers["Location"], auth_url)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")
            self.assertNotIn("Location", responses[0][1])
            self.assertEqual(result["code"], "abc")
        finally:
            server.shutdown()
            thread.join(timeout=5)

    def test_timeout(self):
        server = CallbackServer()
        try:
            with self.assertRaises(AuthError) as ctx:
                server.wait_for_callback(timeout=1)
            self.assertIn("Timed out", str(ctx.exception))
        finally:
            server.shutdown()


class TestAuthorize(unittest.TestCase):
    @patch.dict(os.environ, {"CITECK_PKCE_PROGRESS_JSON": "1"})
    @patch("lib.pkce._exchange_code", return_value={"access_token": "synthetic"})
    @patch("lib.pkce.webbrowser.open")
    @patch("lib.pkce.CallbackServer")
    def test_progress_displays_short_link_without_opening_browser(self, mock_server, mock_browser, mock_exchange):
        server = mock_server.return_value
        server.port = 19433
        server.set_authorization_url.return_value = "http://127.0.0.1:19433/login/synthetic"
        server.wait_for_callback.return_value = {"code": "testcode", "state": "expected"}
        import io
        output = io.StringIO()
        with patch("lib.pkce.generate_state", return_value="expected"), patch("sys.stderr", output):
            tokens = authorize(TOKEN_ENDPOINT, AUTH_ENDPOINT, "citeck-ai-agent")
        event = json.loads(output.getvalue())
        self.assertEqual(event, {"event": "authorization_url", "url": server.set_authorization_url.return_value})
        target = server.set_authorization_url.call_args.args[0]
        self.assertIn("code_challenge=", target)
        self.assertNotIn("code_challenge", output.getvalue())
        mock_browser.assert_not_called()
        server.wait_for_callback.assert_called_once()
        self.assertEqual(tokens, {"access_token": "synthetic"})

    @patch.dict(os.environ, {"CITECK_PKCE_CALLBACK_HOST": "0.0.0.0",
                             "CITECK_PKCE_CALLBACK_PORT": "19433"})
    @patch("lib.pkce._exchange_code")
    @patch("lib.pkce.webbrowser.open")
    @patch("lib.pkce.CallbackServer")
    def test_forwarded_redirect_is_loopback(self, mock_server, mock_browser, mock_exchange):
        mock_server.return_value.port = 19433
        mock_server.return_value.wait_for_callback.return_value = {"code": "testcode", "state": "expected"}
        with patch("lib.pkce.generate_state", return_value="expected"):
            authorize(TOKEN_ENDPOINT, AUTH_ENDPOINT, "nginx")
        from urllib.parse import urlparse, parse_qs
        params = parse_qs(urlparse(mock_browser.call_args.args[0]).query)
        self.assertEqual(params["redirect_uri"], ["http://127.0.0.1:19433/callback"])
        self.assertEqual(mock_exchange.call_args.args[2], params["redirect_uri"][0])
        mock_server.return_value.shutdown.assert_called_once()

    @patch("lib.pkce.webbrowser.open")
    @patch("lib.pkce._exchange_code")
    def test_full_flow(self, mock_exchange, mock_browser):
        mock_exchange.return_value = {
            "access_token": "at",
            "refresh_token": "rt",
            "access_expires_at": time.time() + 300,
            "refresh_expires_at": time.time() + 1800,
        }

        from lib.pkce import authorize, CallbackServer

        original_init = CallbackServer.__init__

        def patched_init(self_server):
            original_init(self_server)
            port = self_server.port

            def send_callback():
                time.sleep(0.3)
                conn = http.client.HTTPConnection("127.0.0.1", port)
                # We need to get the state from the browser URL
                call_args = mock_browser.call_args
                if call_args:
                    import urllib.parse
                    url = call_args[0][0]
                    parsed = urllib.parse.urlparse(url)
                    params = urllib.parse.parse_qs(parsed.query)
                    state = params.get("state", [""])[0]
                else:
                    state = "unknown"
                conn.request("GET", f"/callback?code=testcode&state={state}")
                conn.getresponse()
                conn.close()

            threading.Thread(target=send_callback, daemon=True).start()

        with patch.object(CallbackServer, "__init__", patched_init):
            result = authorize(TOKEN_ENDPOINT, AUTH_ENDPOINT, "nginx", timeout=5)

        self.assertEqual(result["access_token"], "at")
        mock_browser.assert_called_once()
        mock_exchange.assert_called_once()

        # Default scope requests an offline refresh token
        browser_url = mock_browser.call_args[0][0]
        self.assertIn("offline_access", browser_url)


class TestAuthorizeScopeFallback(unittest.TestCase):
    def test_default_scope_includes_offline_access(self):
        self.assertEqual(DEFAULT_SCOPE, "openid offline_access")

    @patch("lib.pkce._authorize_once")
    def test_invalid_scope_retries_with_openid(self, mock_once):
        tokens = {"access_token": "at", "refresh_token": "rt",
                  "access_expires_at": 1.0, "refresh_expires_at": None}
        mock_once.side_effect = [InvalidScopeError("invalid_scope"), tokens]

        result = authorize(TOKEN_ENDPOINT, AUTH_ENDPOINT, "nginx", timeout=5)

        self.assertEqual(result, tokens)
        self.assertEqual(mock_once.call_count, 2)
        first_scope = mock_once.call_args_list[0][0][4]
        second_scope = mock_once.call_args_list[1][0][4]
        self.assertEqual(first_scope, DEFAULT_SCOPE)
        self.assertEqual(second_scope, FALLBACK_SCOPE)

    @patch("lib.pkce._authorize_once")
    def test_invalid_scope_on_fallback_raises(self, mock_once):
        mock_once.side_effect = InvalidScopeError("invalid_scope")

        with self.assertRaises(InvalidScopeError):
            authorize(TOKEN_ENDPOINT, AUTH_ENDPOINT, "nginx", timeout=5,
                      scope=FALLBACK_SCOPE)
        self.assertEqual(mock_once.call_count, 1)

    @patch("lib.pkce._authorize_once")
    def test_other_auth_errors_not_retried(self, mock_once):
        mock_once.side_effect = AuthError("Authorization failed: User denied")

        with self.assertRaises(AuthError):
            authorize(TOKEN_ENDPOINT, AUTH_ENDPOINT, "nginx", timeout=5)
        self.assertEqual(mock_once.call_count, 1)


if __name__ == "__main__":
    unittest.main()
