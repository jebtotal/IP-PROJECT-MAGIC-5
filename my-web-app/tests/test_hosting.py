import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from flask import Flask, session, url_for


APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-publishable-key")

import app as web_app


def request_link(environment):
    """Return the response of a small app configured for the environment."""
    flask_app = Flask(__name__)
    flask_app.secret_key = "test-secret"

    @flask_app.get("/link")
    def link():
        session["seen"] = True
        return url_for("link", _external=True)

    with patch.dict(os.environ, environment):
        web_app.configure_hosting(flask_app)
    return flask_app.test_client().get(
        "/link",
        base_url="http://pentaderp.example",
        headers={"X-Forwarded-Proto": "https"},
    )


class HostingTests(unittest.TestCase):
    def test_hosted_site_builds_https_links_and_secure_cookies(self):
        response = request_link({"RENDER": "true", "FLASK_SECRET_KEY": "test-secret"})

        self.assertEqual(response.text, "https://pentaderp.example/link")
        self.assertIn("Secure", response.headers["Set-Cookie"])
        self.assertIn("SameSite=Lax", response.headers["Set-Cookie"])

    def test_local_site_ignores_proxy_headers_and_keeps_http_cookies(self):
        response = request_link({"RENDER": ""})

        self.assertEqual(response.text, "http://pentaderp.example/link")
        self.assertNotIn("Secure", response.headers["Set-Cookie"])

    def test_hosted_site_requires_a_fixed_secret_key(self):
        with self.assertRaisesRegex(RuntimeError, "FLASK_SECRET_KEY"):
            request_link({"RENDER": "true", "FLASK_SECRET_KEY": ""})


if __name__ == "__main__":
    unittest.main()
