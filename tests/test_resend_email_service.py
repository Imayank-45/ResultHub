import io
import json
import logging
import smtplib
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading
from urllib.error import HTTPError

from backend.utils import email_service as email_module


def _disable_gmail(monkeypatch):
    monkeypatch.delenv("GMAIL_USER", raising=False)
    monkeypatch.delenv("GMAIL_APP_PASSWORD", raising=False)


class FakeResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_real_urllib_request_sends_resend_headers_on_wire(monkeypatch, caplog):
    received = {}
    _disable_gmail(monkeypatch)

    class CaptureHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            received["path"] = self.path
            received["headers"] = {
                name.lower(): value for name, value in self.headers.items()
            }
            length = int(self.headers.get("Content-Length", "0"))
            received["body"] = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), CaptureHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(
            email_module,
            "RESEND_API_URL",
            f"http://127.0.0.1:{server.server_port}/emails",
        )
        for proxy_name in email_module.PROXY_ENV_VARS:
            monkeypatch.delenv(proxy_name, raising=False)
        monkeypatch.setenv("RESEND_API_KEY", "re_test_wire_key")
        monkeypatch.setenv("MAIL_FROM", "onboarding@resend.dev")
        caplog.set_level(logging.INFO, logger=email_module.logger.name)

        assert email_module.EmailService().send_verification_email(
            "recipient@example.com", "123456"
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert received["path"] == "/emails"
    assert received["headers"]["user-agent"] == "ResultHub/1.0"
    assert received["headers"]["accept"] == "application/json"
    assert received["headers"]["content-type"] == "application/json"
    assert received["headers"]["authorization"] == "Bearer re_test_wire_key"
    assert json.loads(received["body"])["text"].find("123456") >= 0
    assert "http_client=urllib.request.urlopen" in caplog.text
    assert "destination_host=127.0.0.1" in caplog.text
    assert "user_agent=ResultHub/1.0" in caplog.text
    assert "re_test_wire_key" not in caplog.text
    assert "123456" not in caplog.text
    assert "recipient@example.com" not in caplog.text


def test_resend_email_uses_server_credentials_and_configured_sender(monkeypatch):
    _disable_gmail(monkeypatch)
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
    _disable_gmail(monkeypatch)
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
            "otp": "654321",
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
    assert "sender=onboarding@resend.dev" in caplog.text
    assert recipient not in caplog.text
    assert "recipient=" not in caplog.text
    assert api_key not in caplog.text
    assert "654321" not in caplog.text


def test_resend_uses_testing_sender_when_mail_from_is_blank(monkeypatch):
    _disable_gmail(monkeypatch)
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


def test_gmail_smtp_connects_with_starttls_and_authenticates(monkeypatch):
    monkeypatch.setenv("GMAIL_USER", "resultai-test@gmail.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "test-app-password")
    monkeypatch.setenv("RESEND_API_KEY", "re_test_resend_key")
    captured = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            captured["connection"] = (host, port, timeout)

        def ehlo(self):
            captured.setdefault("ehlo_count", 0)
            captured["ehlo_count"] += 1

        def starttls(self, context):
            captured["tls_context"] = context

        def login(self, username, password):
            captured["credentials"] = (username, password)

        def send_message(self, message):
            captured["message"] = message
            return {}

        def quit(self):
            captured["quit"] = True

    monkeypatch.setattr(email_module.smtplib, "SMTP", FakeSMTP)
    service = email_module.EmailService()

    assert service.send_verification_email("recipient@example.com", "123456")
    assert captured["connection"] == ("smtp.gmail.com", 587, 10)
    assert captured["ehlo_count"] == 2
    assert captured["tls_context"] is not None
    assert captured["credentials"] == ("resultai-test@gmail.com", "test-app-password")
    assert captured["quit"] is True

    message = captured["message"]
    assert isinstance(message, EmailMessage)
    assert message["From"] == "resultai-test@gmail.com"
    assert message["To"] == "recipient@example.com"
    assert message.get_content_type() == "multipart/alternative"
    assert "123456" in message.get_body(preferencelist=("plain",)).get_content()
    assert "123456" in message.get_body(preferencelist=("html",)).get_content()


def test_gmail_smtp_authentication_failure_returns_failure_without_secrets(
    monkeypatch, caplog
):
    account = "resultai-test@gmail.com"
    app_password = "invalid-test-app-password"
    otp = "654321"
    monkeypatch.setenv("GMAIL_USER", account)
    monkeypatch.setenv("GMAIL_APP_PASSWORD", app_password)
    monkeypatch.delenv("RESEND_API_KEY", raising=False)

    class RejectingSMTP:
        def __init__(self, *_args, **_kwargs):
            pass

        def ehlo(self):
            pass

        def starttls(self, context):
            pass

        def login(self, _username, _password):
            raise smtplib.SMTPAuthenticationError(535, b"authentication failed")

        def quit(self):
            pass

    monkeypatch.setattr(email_module.smtplib, "SMTP", RejectingSMTP)
    service = email_module.EmailService()

    assert service.send_verification_email("recipient@example.com", otp) is False
    assert account not in caplog.text
    assert app_password not in caplog.text
    assert otp not in caplog.text


def test_gmail_smtp_recipient_rejection_returns_failure_without_recipient(
    monkeypatch, caplog
):
    recipient = "recipient@example.com"
    otp = "654321"
    monkeypatch.setenv("GMAIL_USER", "resultai-test@gmail.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "test-app-password")
    monkeypatch.delenv("RESEND_API_KEY", raising=False)

    class RejectingSMTP:
        def __init__(self, *_args, **_kwargs):
            pass

        def ehlo(self):
            pass

        def starttls(self, context):
            pass

        def login(self, _username, _password):
            pass

        def send_message(self, _message):
            return {recipient: (550, b"mailbox unavailable")}

        def quit(self):
            pass

    monkeypatch.setattr(email_module.smtplib, "SMTP", RejectingSMTP)
    service = email_module.EmailService()

    assert service.send_verification_email(recipient, otp) is False
    assert recipient not in caplog.text
    assert otp not in caplog.text
