import json
import logging
import os
import re
import smtplib
from http.client import HTTPException as HTTPClientException
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, getproxies, urlopen

from backend.utils.env_loader import load_dotenv

load_dotenv()

logger = logging.getLogger("result_ai.email_service")
EMAIL_ADDRESS_PATTERN = re.compile(
    r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE
)
OTP_PATTERN = re.compile(r"\b\d{6}\b")
SENSITIVE_RESPONSE_FIELDS = {"otp", "otp_code", "verification_code"}
RESEND_API_URL = "https://api.resend.com/emails"
PROXY_ENV_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


class EmailService:
    def __init__(self):
        self.smtp_host = os.getenv("SMTP_HOST", "smtp.gmail.com")
        self.smtp_port = int(os.getenv("SMTP_PORT", "587"))
        self.smtp_user = os.getenv("SMTP_USER", "").strip()
        self.smtp_password = os.getenv("SMTP_PASSWORD", "").strip()
        self.smtp_from = os.getenv("SMTP_FROM", "ResultAI <noreply@resultai.com>")
        self.smtp_tls = os.getenv("SMTP_TLS", "true").lower() in ("true", "1", "yes")

    def _smtp_is_configured(self) -> bool:
        return bool(self.smtp_host and self.smtp_user and self.smtp_password)

    def _send_with_resend(
        self, to_email: str, subject: str, body_html: str, body_text: str
    ) -> bool:
        api_key = os.getenv("RESEND_API_KEY", "").strip()
        if not api_key:
            return False

        mail_from = os.getenv("MAIL_FROM", "").strip() or "onboarding@resend.dev"
        payload = {
            "from": mail_from,
            "to": [to_email],
            "subject": subject,
            "html": body_html,
            "text": body_text,
        }
        request = Request(
            RESEND_API_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "User-Agent": "ResultHub/1.0",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        proxy_env_vars = [
            name for name in PROXY_ENV_VARS if os.environ.get(name, "").strip()
        ]
        proxy_schemes = sorted(getproxies())
        destination_host = urlsplit(request.full_url).hostname
        client_name = (
            f"{getattr(urlopen, '__module__', type(urlopen).__module__)}."
            f"{getattr(urlopen, '__qualname__', type(urlopen).__qualname__)}"
        )
        logger.info(
            "Resend HTTP request diagnostics: http_client=%s destination_host=%s "
            "user_agent=%s proxy_env_vars=%s proxy_schemes=%s",
            client_name,
            destination_host,
            request.get_header("User-agent"),
            ",".join(proxy_env_vars) or "none",
            ",".join(proxy_schemes) or "none",
        )
        try:
            with urlopen(request, timeout=10) as response:
                if 200 <= response.status < 300:
                    return True
                logger.error("Resend email request failed with HTTP %s.", response.status)
        except HTTPError as exc:
            self._log_resend_error(exc, api_key, mail_from)
        except (URLError, TimeoutError, OSError, HTTPClientException) as exc:
            logger.error("Resend email request failed (%s).", type(exc).__name__)
        return False

    @staticmethod
    def _redact_resend_data(value: Any, api_key: str) -> Any:
        if isinstance(value, dict):
            return {
                key: (
                    "[REDACTED]"
                    if str(key).lower() in SENSITIVE_RESPONSE_FIELDS
                    else EmailService._redact_resend_data(item, api_key)
                )
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [EmailService._redact_resend_data(item, api_key) for item in value]
        if isinstance(value, str):
            redacted = value.replace(api_key, "[REDACTED]")
            redacted = EMAIL_ADDRESS_PATTERN.sub("[REDACTED_EMAIL]", redacted)
            return OTP_PATTERN.sub("[REDACTED_OTP]", redacted)
        return value

    def _log_resend_error(
        self, error: HTTPError, api_key: str, mail_from: str
    ) -> None:
        try:
            response_body = error.read().decode("utf-8", errors="replace")
        except OSError as exc:
            logger.error(
                "Resend email request failed: status=%s sender=%s "
                "error_name=%s error_message=%s response_read_error=%s",
                error.code,
                mail_from.replace(api_key, "[REDACTED]"),
                None,
                None,
                type(exc).__name__,
            )
            return

        try:
            response_payload = json.loads(response_body)
        except json.JSONDecodeError:
            response_payload = response_body

        safe_payload = self._redact_resend_data(response_payload, api_key)
        error_name = (
            response_payload.get("name")
            if isinstance(response_payload, dict)
            else None
        )
        error_message = (
            response_payload.get("message")
            if isinstance(response_payload, dict)
            else None
        )
        safe_name = self._redact_resend_data(error_name, api_key)
        safe_message = self._redact_resend_data(error_message, api_key)
        logger.error(
            "Resend email request failed: status=%s sender=%s "
            "error_name=%s error_message=%s response=%s",
            error.code,
            mail_from.replace(api_key, "[REDACTED]"),
            safe_name,
            safe_message,
            json.dumps(safe_payload, ensure_ascii=True),
        )

    def _send_with_smtp(
        self, to_email: str, subject: str, body_html: str, body_text: str
    ) -> bool:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = self.smtp_from
        msg["To"] = to_email
        msg.attach(MIMEText(body_text, "plain"))
        msg.attach(MIMEText(body_html, "html"))

        server = None
        try:
            server = smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=10)
            if self.smtp_tls:
                server.starttls()
            server.login(self.smtp_user, self.smtp_password)
            server.sendmail(self.smtp_from, [to_email], msg.as_string())
            return True
        except (smtplib.SMTPException, OSError) as exc:
            logger.error("SMTP email request failed (%s).", type(exc).__name__)
            return False
        finally:
            if server is not None:
                try:
                    server.quit()
                except (smtplib.SMTPException, OSError):
                    try:
                        server.close()
                    except OSError as exc:
                        logger.warning(
                            "SMTP connection cleanup failed (%s).",
                            type(exc).__name__,
                        )

    def _send_raw_email(
        self, to_email: str, subject: str, body_html: str, body_text: str
    ) -> bool:
        if os.getenv("RESEND_API_KEY", "").strip():
            return self._send_with_resend(to_email, subject, body_html, body_text)
        if self._smtp_is_configured():
            return self._send_with_smtp(to_email, subject, body_html, body_text)

        logger.error("Email delivery is not configured.")
        return False

    def _otp_email(self, to_email: str, otp_code: str, purpose: str) -> bool:
        is_verification = purpose == "Email Verification"
        subject = (
            "Verify Your ResultAI Account - OTP Code"
            if is_verification
            else "Reset Your ResultAI Password - OTP Code"
        )
        heading = (
            "ResultAI Account Verification"
            if is_verification
            else "Password Reset Request"
        )
        instruction = (
            "Use this code to verify your email address:"
            if is_verification
            else "Use this code to reset your password:"
        )
        body_text = (
            f"{heading}\n\n{instruction}\n{otp_code}\n"
            "This code is valid for 10 minutes. Do not share it with anyone."
        )
        accent = "#38bdf8" if is_verification else "#f43f5e"
        body_html = f"""
        <html>
          <body style="font-family: Arial, sans-serif; background: #0f172a; color: #f8fafc; padding: 20px;">
            <div style="max-width: 500px; margin: auto; background: #1e293b; border-radius: 12px; padding: 30px; text-align: center;">
              <h2 style="color: {accent};">{heading}</h2>
              <p>{instruction}</p>
              <p style="font-size: 32px; font-weight: bold; letter-spacing: 6px; color: {accent};">{otp_code}</p>
              <p>This code expires in 10 minutes. Do not share it with anyone.</p>
            </div>
          </body>
        </html>
        """
        return self._send_raw_email(to_email, subject, body_html, body_text)

    def send_verification_email(self, to_email: str, otp_code: str) -> bool:
        return self._otp_email(to_email, otp_code, "Email Verification")

    def send_password_reset_email(self, to_email: str, otp_code: str) -> bool:
        return self._otp_email(to_email, otp_code, "Password Reset")


email_service = EmailService()
