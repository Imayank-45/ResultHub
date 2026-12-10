import io
import json
from urllib.error import HTTPError

from backend.utils import email_service as email_module


class FakeResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_resend_email_uses_server_credentials_and_configured_sender(monkeypatch):
    api_key = "re_test_key_not_for_real_use"
    monkeypatch.setenv("RESEND_API_KEY", api_key)
    monkeypatch.setenv("MAIL_FROM", "onboarding@resend.dev")
    captured = {}

    def fake_urlopen(request, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(email_module, "urlopen", fake_urlopen)
    service = email_module.EmailService()

    assert service.send_verification_email("recipient@example.com", "123456") is True
    request = captured["request"]
    body = json.loads(request.data)
    assert request.full_url == "https://api.resend.com/emails"
    assert request.get_header("Authorization") == f"Bearer {api_key}"
    headers = {name.lower(): value for name, value in request.header_items()}
    assert headers["user-agent"] == "ResultHub/1.0"
    assert headers["accept"] == "application/json"
    assert headers["content-type"] == "application/json"
    assert body["from"] == "onboarding@resend.dev"
    assert body["to"] == ["recipient@example.com"]
    assert "123456" in body["text"]
    assert captured["timeout"] == 10


def test_resend_provider_error_returns_failure_without_logging_secret(monkeypatch, caplog):
    api_key = "re_test_key_never_log"
    recipient = "recipient@example.com"
    monkeypatch.setenv("RESEND_API_KEY", api_key)
    monkeypatch.setenv("MAIL_FROM", "onboarding@resend.dev")
    error_body = json.dumps(
        {
            "statusCode": 403,
            "name": "validation_error",
            "message": (
                f"Invalid API key {api_key} for {recipient}. "
                "Check the configured credentials."
            ),
            "details": {"reason": "access_denied"},
        }
    ).encode()
    monkeypatch.setattr(
        email_module,
        "urlopen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            HTTPError(
                "https://api.resend.com/emails",
                403,
                "Forbidden",
                {},
                io.BytesIO(error_body),
            )
        ),
    )
    service = email_module.EmailService()

    assert service.send_password_reset_email(recipient, "654321") is False
    assert "status=403" in caplog.text
    assert "error_name=validation_error" in caplog.text
    assert "Invalid API key [REDACTED] for [REDACTED_EMAIL]." in caplog.text
    assert '"details": {"reason": "access_denied"}' in caplog.text
    assert "recipient=r***@example.com" in caplog.text
    assert "sender=onboarding@resend.dev" in caplog.text
    assert recipient not in caplog.text
    assert api_key not in caplog.text
    assert "654321" not in caplog.text


def test_resend_uses_testing_sender_when_mail_from_is_blank(monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test_key_not_for_real_use")
    monkeypatch.setenv("MAIL_FROM", "  ")
    captured = {}

    def fake_urlopen(request, timeout):
        captured["body"] = json.loads(request.data)
        return FakeResponse()

    monkeypatch.setattr(email_module, "urlopen", fake_urlopen)
    service = email_module.EmailService()

    assert service.send_verification_email("recipient@example.com", "123456") is True
    assert captured["body"]["from"] == "onboarding@resend.dev"
