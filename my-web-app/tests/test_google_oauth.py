import base64
import hashlib
import os
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
from unittest.mock import MagicMock, patch


APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-publishable-key")

import app as web_app


class GoogleOAuthTests(unittest.TestCase):
    def test_google_sign_in_is_available_from_login_and_registration(self):
        test_client = web_app.app.test_client()

        login_page = test_client.get("/login")
        register_page = test_client.get("/register")
        landing_page = test_client.get("/")

        self.assertIn(b"Continue with Google", login_page.data)
        self.assertIn(b'href="/auth/google"', login_page.data)
        self.assertIn(b"Continue with Google", register_page.data)
        self.assertIn(b'href="/auth/google"', register_page.data)
        # The landing page holds both the sign-in and the registration dialog.
        self.assertEqual(landing_page.data.count(b"Continue with Google"), 2)
        self.assertEqual(landing_page.data.count(b'href="/auth/google"'), 2)

    def test_google_login_starts_pkce_flow_and_stores_verifier(self):
        with web_app.app.test_client() as client:
            response = client.get("/auth/google")

            self.assertEqual(response.status_code, 302)
            location = urlparse(response.headers["Location"])
            self.assertEqual(location.netloc, urlparse(web_app.url).netloc)
            self.assertEqual(location.path, "/auth/v1/authorize")
            query = parse_qs(location.query)
            self.assertEqual(query["provider"], ["google"])
            self.assertEqual(query["code_challenge_method"], ["s256"])

            with client.session_transaction() as browser_session:
                verifier = browser_session["google_oauth_code_verifier"]
            challenge = base64.urlsafe_b64encode(
                hashlib.sha256(verifier.encode("ascii")).digest()
            ).rstrip(b"=").decode("ascii")
            self.assertEqual(query["code_challenge"], [challenge])

    def test_google_callback_exchanges_code_and_establishes_approved_session(self):
        client = MagicMock()
        client.auth.exchange_code_for_session.return_value = SimpleNamespace(
            session=SimpleNamespace(
                access_token="access-token",
                refresh_token="refresh-token",
                expires_at=1234567890,
            ),
            user=SimpleNamespace(
                id="user-id",
                user_metadata={"must_set_password": False},
            ),
        )
        test_client = web_app.app.test_client()
        with test_client.session_transaction() as browser_session:
            browser_session["google_oauth_code_verifier"] = "pkce-verifier"

        with (
            patch.object(web_app, "get_supabase_client", return_value=client),
            patch.object(
                web_app,
                "get_current_profile",
                return_value={"status": "approved", "blocked": False},
            ),
        ):
            response = test_client.get("/auth/google/callback?code=auth-code")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/")
        client.auth.exchange_code_for_session.assert_called_once_with(
            {"auth_code": "auth-code", "code_verifier": "pkce-verifier"}
        )
        with test_client.session_transaction() as browser_session:
            self.assertEqual(browser_session["user_id"], "user-id")
            self.assertEqual(browser_session["access_token"], "access-token")
            self.assertNotIn("google_oauth_code_verifier", browser_session)

    def test_google_callback_rejects_missing_pkce_verifier(self):
        response = web_app.app.test_client().get("/auth/google/callback?code=auth-code")

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Google sign-in could not be verified", response.data)

    def test_google_callback_keeps_new_accounts_pending(self):
        client = MagicMock()
        client.auth.exchange_code_for_session.return_value = SimpleNamespace(
            session=SimpleNamespace(
                access_token="access-token",
                refresh_token="refresh-token",
                expires_at=1234567890,
            ),
            user=SimpleNamespace(
                id="pending-user",
                user_metadata={"must_set_password": False},
            ),
        )
        test_client = web_app.app.test_client()
        with test_client.session_transaction() as browser_session:
            browser_session["google_oauth_code_verifier"] = "pkce-verifier"

        with (
            patch.object(web_app, "get_supabase_client", return_value=client),
            patch.object(
                web_app,
                "get_current_profile",
                return_value={"status": "pending", "blocked": False},
            ),
        ):
            response = test_client.get("/auth/google/callback?code=auth-code")

        self.assertEqual(response.status_code, 403)
        self.assertIn(b"pending administrator approval", response.data)
        with test_client.session_transaction() as browser_session:
            self.assertNotIn("access_token", browser_session)


if __name__ == "__main__":
    unittest.main()
