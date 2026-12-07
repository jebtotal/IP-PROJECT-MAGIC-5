import os
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx


APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-publishable-key")

import app as web_app


BREVO = {
    "BREVO_API_KEY": "test-brevo-key",
    "MAIL_DEFAULT_SENDER": "sender@example.com",
    "MAIL_SERVER": "",
}
SMTP = {
    "BREVO_API_KEY": "",
    "MAIL_DEFAULT_SENDER": "sender@example.com",
    "MAIL_SERVER": "smtp.example.com",
    "MAIL_USERNAME": "",
    "MAIL_PASSWORD": "",
}


class PasswordResetEmailTests(unittest.TestCase):
    def request_reset(self):
        user = SimpleNamespace(id="user-1", email="user@example.com")
        with patch.object(web_app, "get_reset_user", return_value=user):
            return web_app.app.test_client().post(
                "/api/forgot-password", json={"email": "user@example.com"}
            )

    def test_brevo_is_used_when_its_key_is_set(self):
        with (
            patch.dict(os.environ, BREVO),
            patch.object(web_app.httpx, "post", return_value=httpx.Response(201)) as post,
            patch.object(web_app.smtplib, "SMTP") as smtp,
        ):
            response = self.request_reset()

        self.assertEqual(response.status_code, 200)
        smtp.assert_not_called()
        self.assertEqual(post.call_args.args[0], "https://api.brevo.com/v3/smtp/email")
        self.assertEqual(post.call_args.kwargs["headers"]["api-key"], "test-brevo-key")
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["sender"], {"name": "PentadERP", "email": "sender@example.com"})
        self.assertEqual(body["to"], [{"email": "user@example.com"}])
        self.assertEqual(body["subject"], "Reset your PentadERP password")
        for content in ("textContent", "htmlContent"):
            self.assertIn("/reset-password?token=", body[content])

    def test_smtp_is_used_without_a_brevo_key(self):
        with (
            patch.dict(os.environ, SMTP),
            patch.object(web_app.httpx, "post") as post,
            patch.object(web_app.smtplib, "SMTP") as smtp,
        ):
            response = self.request_reset()

        self.assertEqual(response.status_code, 200)
        post.assert_not_called()
        smtp.return_value.__enter__.return_value.send_message.assert_called_once()

    def test_email_failures_return_a_clear_message(self):
        failures = {
            "brevo rejects": (BREVO, web_app.httpx, "post", {"return_value": httpx.Response(401)}),
            "brevo unreachable": (
                BREVO, web_app.httpx, "post", {"side_effect": httpx.ConnectError("down")}
            ),
            "smtp blocked": (
                SMTP, web_app.smtplib, "SMTP",
                {"side_effect": OSError(101, "Network is unreachable")},
            ),
        }
        for name, (environment, target, attribute, behavior) in failures.items():
            with (
                self.subTest(name),
                patch.dict(os.environ, environment),
                patch.object(target, attribute, **behavior),
                self.assertLogs(web_app.app.logger, "ERROR"),
            ):
                response = self.request_reset()
                self.assertEqual(response.status_code, 502)
                self.assertIn("Password reset service is unavailable", response.json["error"])


if __name__ == "__main__":
    unittest.main()
