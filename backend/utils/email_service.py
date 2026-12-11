import json
import logging
import os
import re
from http.client import HTTPException as HTTPClientException
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, getproxies, urlopen

from backend.utils.env_loader import load_dotenv

load_dotenv()

logger = logging.getLogger("result_ai.email_service")
RESEND_API_URL = "https://api.resend.com/emails"
PROXY_ENV_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


class EmailDeliveryError(Exception):
    """Safe provider error suitable for an API response."""


class EmailService:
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
                    logger.info("Resend accepted an email request (status=%s).", response.status)
                    return True
                logger.error("Resend email request failed with HTTP %s.", response.status)
        except HTTPError as exc:
            error_name, response_body = self._log_resend_error(exc)
            raise EmailDeliveryError(
                self._resend_error_message(
                    exc.code, error_name, response_body, mail_from
                )
            ) from None
        except (URLError, TimeoutError, OSError, HTTPClientException) as exc:
            logger.error("Resend email request failed (%s).", type(exc).__name__)
        return False

    @staticmethod
    def _log_resend_error(error: HTTPError) -> tuple[Optional[str], str]:
        try:
            response_body = error.read().decode("utf-8", errors="replace")
        except OSError as exc:
            logger.error(
                "Resend email request failed: status=%s response_read_error=%s",
                error.code,
                type(exc).__name__,
            )
            return None, ""

        try:
            response_payload = json.loads(response_body)
            response_format = "json"
        except json.JSONDecodeError:
            response_payload = None
            response_format = "text"

        error_name = (
            response_payload.get("name")
            if isinstance(response_payload, dict)
            and isinstance(response_payload.get("name"), str)
            else None
        )
        if error_name and not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", error_name):
            error_name = "unknown"
        logger.error(
            "Resend email request failed: status=%s error_name=%s response_format=%s",
            error.code,
            error_name,
            response_format,
        )
        return error_name, response_body

    @staticmethod
    def _resend_error_message(
        status_code: int,
        error_name: Optional[str],
        response_body: str,
        mail_from: str,
    ) -> str:
        normalized_name = (error_name or "").lower()
        if "1010" in response_body:
            return "The email request was blocked by a network security filter. Please try again later."
        if status_code == 401:
            return "Email service authentication failed. Verify the backend RESEND_API_KEY."
        if status_code == 403 and normalized_name == "validation_error":
            if mail_from != "onboarding@resend.dev":
                return (
                    "Resend rejected this sender or recipient. Verify that MAIL_FROM "
                    "uses a verified domain and that the recipient is allowed."
                )
            return (
                "Resend rejected this sender or recipient. The onboarding@resend.dev "
                "testing sender can only send to the email registered with the Resend "
                "account; sending to other recipients requires a verified custom domain."
            )
        if status_code == 403:
            return "Resend denied this email request. Check the Resend account and sender configuration."
        if status_code == 400 and normalized_name == "validation_error":
            domain_hint = (
                " Sending to other recipients requires a verified custom domain."
                if mail_from == "onboarding@resend.dev"
                else " Verify that MAIL_FROM uses a verified sending domain."
            )
            return (
                "Resend rejected the email request. Check the recipient and MAIL_FROM."
                + domain_hint
            )
        if status_code == 400:
            return "Resend rejected the email request. Check the request and sender configuration."
        if status_code == 429:
            return "Resend rate limit reached. Please wait before requesting another email."
        if status_code >= 500:
            return "Resend is temporarily unavailable. Please try again later."
        return f"Resend rejected the email request (HTTP {status_code})."

    def _send_raw_email(
        self, to_email: str, subject: str, body_html: str, body_text: str
    ) -> bool:
        if os.getenv("RESEND_API_KEY", "").strip():
            return self._send_with_resend(to_email, subject, body_html, body_text)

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
