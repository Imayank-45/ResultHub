import io
import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError, URLError

import pytest

from backend.utils import email_service as email_module


class FakeResponse:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_real_urllib_request_sends_resend_request_on_wire(monkeypatch, caplog):
    received = {}

    class CaptureHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            received["path"] = self.path
            received["headers"] = {
                name.lower(): value for name, value in self.headers.items()
            }
            length = int(self.headers.get("Content-Length", "0"))
            received["body"] = self.rfile.read(length)
            self.send_response(201)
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
    assert received["headers"]["authorization"] == (
        f"Bearer {os.environ['RESEND_API_KEY']}"
    )
    payload = json.loads(received["body"])
    assert payload["from"] == "onboarding@resend.dev"
    assert payload["to"] == ["recipient@example.com"]
    assert "123456" in payload["text"]
    assert "re_test_wire_key" not in caplog.text
    assert "123456" not in caplog.text
    assert "recipient@example.com" not in caplog.text
    assert "accepted an email request" in caplog.text


@pytest.mark.parametrize("status_code", [200, 201])
def test_resend_accepts_success_status_codes(monkeypatch, status_code):
    monkeypatch.setenv("RESEND_API_KEY", "re_test_key_not_for_real_use")
    captured = {}

    def fake_urlopen(request, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return FakeResponse(status_code)

    monkeypatch.setattr(email_module, "urlopen", fake_urlopen)
    service = email_module.EmailService()

    assert service.send_verification_email("recipient@example.com", "123456") is True
    request = captured["request"]
    body = json.loads(request.data)
    assert request.full_url == "https://api.resend.com/emails"
    assert request.get_header("Authorization") == (
        f"Bearer {os.environ['RESEND_API_KEY']}"
    )
    headers = {name.lower(): value for name, value in request.header_items()}
    assert headers["content-type"] == "application/json"
    assert body["from"] == "onboarding@resend.dev"
    assert body["to"] == ["recipient@example.com"]
    assert "123456" in body["text"]
    assert captured["timeout"] == 10


def _http_error(status_code, response_body):
    return HTTPError(
        "https://api.resend.com/emails",
        status_code,
        "Provider error",
        {},
        io.BytesIO(response_body),
    )


@pytest.mark.parametrize(
    ("status_code", "response_body", "expected_message"),
    [
        (
            400,
            b'{"name":"validation_error","message":"bad payload"}',
            "Check the recipient and MAIL_FROM",
        ),
        (
            401,
            b'{"name":"authentication_error","message":"invalid"}',
            "Verify the backend RESEND_API_KEY",
        ),
        (
            403,
            b'{"name":"validation_error","message":"recipient rejected"}',
            "only send to the email registered with the Resend account",
        ),
        (
            403,
            b'{"name":"access_denied","message":"denied"}',
            "Resend denied this email request",
        ),
        (
            429,
            b'{"name":"rate_limit_exceeded","message":"slow down"}',
            "Resend rate limit reached",
        ),
        (
            500,
            b'{"name":"internal_server_error","message":"failure"}',
            "Resend is temporarily unavailable",
        ),
        (
            403,
            b"error code: 1010",
            "blocked by a network security filter",
        ),
    ],
)
def test_resend_http_errors_are_mapped_to_safe_messages(
    monkeypatch, caplog, status_code, response_body, expected_message
):
    api_key = "re_test_key_never_log"
    monkeypatch.setenv("RESEND_API_KEY", api_key)
    monkeypatch.setenv("MAIL_FROM", "onboarding@resend.dev")
    recipient = "private-recipient@example.com"
    otp = "654321"
    response_body = response_body.replace(b"recipient rejected", recipient.encode())
    response_body = response_body.replace(b"bad payload", api_key.encode())
    response_body = response_body.replace(b"failure", otp.encode())

    monkeypatch.setattr(
        email_module,
        "urlopen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            _http_error(status_code, response_body)
        ),
    )
    service = email_module.EmailService()

    with pytest.raises(email_module.EmailDeliveryError, match=expected_message):
        service.send_verification_email(recipient, otp)

    assert api_key not in caplog.text
    assert recipient not in caplog.text
    assert otp not in caplog.text
    assert "message=" not in caplog.text


def test_resend_network_failure_returns_failure_without_sensitive_logging(
    monkeypatch, caplog
):
    monkeypatch.setenv("RESEND_API_KEY", "re_test_key_never_log")
    monkeypatch.setattr(
        email_module,
        "urlopen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(URLError("connection failed")),
    )

    assert email_module.EmailService().send_verification_email(
        "recipient@example.com", "123456"
    ) is False
    assert "URLError" in caplog.text
    assert "recipient@example.com" not in caplog.text
    assert "123456" not in caplog.text
