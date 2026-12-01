import hmac
import json
import os
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker
from testcontainers.postgres import PostgresContainer

import models
from database import engine, get_db
from src.api import app

postgres = PostgresContainer("postgres:17-alpine").start()

DATABASE_URL = postgres.get_connection_url(driver="psycopg")
os.environ["DATABASE_URL"] = DATABASE_URL

models.Base.metadata.create_all(bind=engine)

TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

client = TestClient(app)


def override_get_db():
    database = TestingSessionLocal()
    yield database
    database.close()


app.dependency_overrides[get_db] = override_get_db


class TestWebhook(TestCase):
    github_secret = "github-test-secret"

    def setUp(self):
        os.environ["NEXTCLOUD_URL"] = "https://nextcloud.example.com"
        os.environ["NEXTCLOUD_TALK_TOKEN"] = "test-token"
        os.environ["NEXTCLOUD_TALK_SECRET"] = "test-secret"
        self.github_alert = {
            "number": 42,
            "html_url": "https://github.com/example/project/security/code-scanning/42",
        }

    def test_missing_body(self):
        api_key = os.environ["API_KEY"]
        header = {"X-API-KEY": api_key}
        response = client.post("/webhook/databasus", headers=header, json={})
        assert response.status_code == 422

    def test_empty_header(self):
        api_key = os.environ["API_KEY"]
        header = {"X-API-KEY": api_key}
        response = client.post(
            "/webhook/databasus",
            headers=header,
            json={"header": "", "message": "hello"},
        )
        assert response.status_code == 422

    def test_empty_message(self):
        api_key = os.environ["API_KEY"]
        header = {"X-API-KEY": api_key}
        response = client.post(
            "/webhook/databasus",
            headers=header,
            json={"header": "title", "message": ""},
        )
        assert response.status_code == 422

    def test_not_configured(self):
        api_key = os.environ["API_KEY"]
        header = {"X-API-KEY": api_key}
        del os.environ["NEXTCLOUD_URL"]
        try:
            response = client.post(
                "/webhook/databasus",
                headers=header,
                json={"header": "title", "message": "hello"},
            )
            assert response.status_code == 500
        finally:
            os.environ["NEXTCLOUD_URL"] = "https://nextcloud.example.com"

    def test_insecure_url(self):
        api_key = os.environ["API_KEY"]
        header = {"X-API-KEY": api_key}
        os.environ["NEXTCLOUD_URL"] = "http://nextcloud.example.com"
        try:
            response = client.post(
                "/webhook/databasus",
                headers=header,
                json={"header": "title", "message": "hello"},
            )
            assert response.status_code == 500
        finally:
            os.environ["NEXTCLOUD_URL"] = "https://nextcloud.example.com"

    @patch("controllers.webhook.TalkMessenger.send", return_value=True)
    def test_send_message(self, mock_send):
        api_key = os.environ["API_KEY"]
        header = {"X-API-KEY": api_key}
        response = client.post(
            "/webhook/databasus",
            headers=header,
            json={"header": "title", "message": "hello"},
        )
        assert response.status_code == 200
        assert response.json() == {"status": "sent"}
        mock_send.assert_called_once_with("**title**\nhello")

    @patch("controllers.webhook.TalkMessenger.send", return_value=False)
    def test_send_message_failure(self, mock_send):
        api_key = os.environ["API_KEY"]
        header = {"X-API-KEY": api_key}
        response = client.post(
            "/webhook/databasus",
            headers=header,
            json={"header": "title", "message": "hello"},
        )
        assert response.status_code == 502

    def test_missing_api_key(self):
        response = client.post(
            "/webhook/databasus",
            json={"header": "title", "message": "hello"},
        )
        assert response.status_code in (401, 422)

    def deliver_github(self, event, payload, *, secret=github_secret):
        body = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json", "X-GitHub-Event": event}
        if secret is not None:
            signature = hmac.digest(secret.encode(), body, "sha256").hex()
            headers["X-Hub-Signature-256"] = f"sha256={signature}"

        with patch.dict(
            os.environ,
            {
                "GITHUB_WEBHOOK_SECRET": self.github_secret,
                "GITHUB_NEXTCLOUD_TALK_TOKEN": "github-test-token",
                "GITHUB_NEXTCLOUD_TALK_SECRET": "github-talk-test-secret",
            },
        ):
            return client.post(
                "/webhook/github/code-scanning", content=body, headers=headers
            )

    @patch("controllers.webhook.TalkMessenger.send", return_value=True)
    def test_github_notifies_for_created_and_updated_alerts(self, mock_send):
        actions = {
            "created": "created",
            "fixed": "fixed",
            "closed_by_user": "dismissed",
            "reopened": "reopened",
            "reopened_by_user": "reopened",
            "updated_assignment": "assignment updated",
        }
        for action, description in actions.items():
            with self.subTest(action=action):
                mock_send.reset_mock()
                response = self.deliver_github(
                    "code_scanning_alert",
                    {
                        "action": action,
                        "alert": self.github_alert,
                        "repository": {"full_name": "example/project"},
                    },
                )
                assert response.status_code == 200
                assert response.json() == {"status": "sent"}
                mock_send.assert_called_once_with(
                    f"**GitHub code scanning alert {description}**\n"
                    f"example/project #42\n{self.github_alert['html_url']}"
                )

    @patch("controllers.webhook.TalkMessenger.send", return_value=True)
    def test_github_includes_trivy_vulnerability_details(self, mock_send):
        instance = {
            "ref": "refs/heads/main",
            "message": {
                "text": (
                    "Package: example-lib\nInstalled Version: 1:2.0-r1\n"
                    "Vulnerability EXAMPLE-123\nSeverity: CRITICAL\n"
                    "Fixed Version: 1:2.0-r2, 1:2.1-r1\nLink: https://example.com/advisory"
                )
            },
        }
        for action, instance_data in (
            ("created", {"instances": [instance]}),
            ("reopened", {"most_recent_instance": instance}),
        ):
            with self.subTest(action=action):
                mock_send.reset_mock()
                response = self.deliver_github(
                    "code_scanning_alert",
                    {
                        "action": action,
                        "ref": "refs/heads/main",
                        "alert": {
                            **self.github_alert,
                            "tool": {"name": "Trivy"},
                            **instance_data,
                        },
                        "repository": {"full_name": "example/project"},
                    },
                )
                assert response.status_code == 200
                mock_send.assert_called_once_with(
                    f"**GitHub code scanning alert {action}**\nexample/project #42\n"
                    "Package: example-lib\nSeverity: CRITICAL\n"
                    "Installed Version: 1:2.0-r1\nFixed Version: 1:2.0-r2, 1:2.1-r1\n"
                    f"{self.github_alert['html_url']}"
                )

    @patch("controllers.webhook.TalkMessenger.send", return_value=True)
    def test_github_trivy_secret_omits_match_text(self, mock_send):
        response = self.deliver_github(
            "code_scanning_alert",
            {
                "action": "created",
                "alert": {
                    **self.github_alert,
                    "tool": {"name": "Trivy"},
                    "most_recent_instance": {
                        "message": {
                            "text": "Secret Test Token\nSeverity: HIGH\nMatch: redacted-fixture"
                        }
                    },
                },
                "repository": {"full_name": "example/project"},
            },
        )
        assert response.status_code == 200
        mock_send.assert_called_once_with(
            "**GitHub code scanning alert created**\nexample/project #42\n"
            f"Severity: HIGH\n{self.github_alert['html_url']}"
        )

    @patch("controllers.webhook.TalkMessenger.send", return_value=True)
    def test_github_ignores_other_deliveries(self, mock_send):
        for event, payload in (
            ("ping", {"zen": "Keep it simple."}),
            ("issues", {"action": "created"}),
            ("code_scanning_alert", {"action": "appeared_in_branch"}),
            ("code_scanning_alert", {"action": "unknown"}),
        ):
            with self.subTest(event=event, payload=payload):
                response = self.deliver_github(event, payload)
                assert response.status_code == 200
                assert response.json() == {"status": "ignored"}
                mock_send.assert_not_called()

    @patch("controllers.webhook.TalkMessenger.send", return_value=True)
    def test_github_rejects_unverified_deliveries(self, mock_send):
        for secret in (None, "wrong-secret"):
            with self.subTest(secret=secret):
                response = self.deliver_github(
                    "code_scanning_alert", {"action": "created"}, secret=secret
                )
                assert response.status_code == 401
                mock_send.assert_not_called()

    @patch("controllers.webhook.TalkMessenger.send", return_value=True)
    def test_github_rejects_incomplete_alerts(self, mock_send):
        response = self.deliver_github(
            "code_scanning_alert", {"action": "created", "alert": self.github_alert}
        )
        assert response.status_code == 422
        mock_send.assert_not_called()

    @patch("controllers.webhook.TalkMessenger.send", return_value=False)
    def test_github_reports_talk_delivery_failure(self, mock_send):
        response = self.deliver_github(
            "code_scanning_alert",
            {
                "action": "created",
                "alert": self.github_alert,
                "repository": {"full_name": "example/project"},
            },
        )
        assert response.status_code == 502
        mock_send.assert_called_once()
