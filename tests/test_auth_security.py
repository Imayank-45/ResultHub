import io
import json
import os
import sys
import time
from datetime import datetime, timedelta
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# Ensure root directory is on sys.path
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from backend.auth_router import auth_router, email_service
from backend.db.database import Base, get_db
from backend.db.models import User, RefreshTokenSession, AuthSecurityToken
from backend.utils import email_service as email_module
from backend.db.auth import (
    create_access_token,
    create_refresh_token,
    create_refresh_token_session,
    get_password_hash,
    hash_token,
)
from backend.utils.rate_limiter import login_rate_limiter

app = FastAPI()
app.include_router(auth_router)
client = TestClient(app)
SessionLocal = None

@pytest.fixture(autouse=True)
def setup_db(tmp_path, monkeypatch):
    global SessionLocal
    engine = create_engine(
        f"sqlite:///{tmp_path / 'auth_security.sqlite'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    test_session = sessionmaker(bind=engine)
    SessionLocal = test_session
    sent_otps = {}

    def override_get_db():
        db = test_session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app.state.sent_otps = sent_otps
    monkeypatch.setattr(
        email_service,
        "send_verification_email",
        lambda email, otp: sent_otps.__setitem__((email, "email_verification"), otp) is None,
    )
    monkeypatch.setattr(
        email_service,
        "send_password_reset_email",
        lambda email, otp: sent_otps.__setitem__((email, "password_reset"), otp) is None,
    )
    login_rate_limiter._failed_attempts.clear()
    yield
    app.dependency_overrides.clear()
    engine.dispose()
    login_rate_limiter._failed_attempts.clear()

def test_01_rate_limiting_login_brute_force():
    """Verify that 5 failed attempts trigger HTTP 429 Too Many Requests."""
    test_ip = "192.168.1.100"
    headers = {"X-Forwarded-For": test_ip}

    # Reset rate limiter state for test IP
    login_rate_limiter._failed_attempts[test_ip] = []

    # Send 5 failed login attempts
    for i in range(5):
        resp = client.post("/api/auth/login", json={"email": "nonexistent@testsecurity.com", "password": "wrongpassword123"}, headers=headers)
        assert resp.status_code == 401

    # 6th attempt must return HTTP 429
    resp = client.post("/api/auth/login", json={"email": "nonexistent@testsecurity.com", "password": "wrongpassword123"}, headers=headers)
    assert resp.status_code == 429
    assert "Too many failed login attempts" in resp.json()["detail"]

    # Clean up rate limiter
    login_rate_limiter._failed_attempts[test_ip] = []


def test_02_valid_login_and_refresh_token_session():
    """Verify valid login registers session in DB and returns valid access token."""
    db = SessionLocal()
    user = User(
        name="Security Test User",
        email="testuser@testsecurity.com",
        password_hash=get_password_hash("Password123!"),
        is_active=True,
        email_verified=True
    )
    db.add(user)
    db.commit()
    db.close()

    # Valid login
    resp = client.post("/api/auth/login", json={"email": "testuser@testsecurity.com", "password": "Password123!"})
    assert resp.status_code == 200
    data = resp.json()
    assert "access_token" in data
    assert "refresh_token" in data
    assert data["user"]["email"] == "testuser@testsecurity.com"
    assert data["user"]["email_verified"] is True

    # Verify session is persisted in DB
    db = SessionLocal()
    ref_hash = hash_token(data["refresh_token"])
    session = db.query(RefreshTokenSession).filter(RefreshTokenSession.token_hash == ref_hash).first()
    assert session is not None
    assert session.is_revoked is False
    db.close()


def test_03_logout_revokes_current_refresh_token():
    """Verify logging out revokes the refresh token in database and blocks refresh."""
    db = SessionLocal()
    user = User(
        name="Logout Test User",
        email="logoutuser@testsecurity.com",
        password_hash=get_password_hash("Password123!"),
        is_active=True,
        email_verified=True
    )
    db.add(user)
    db.commit()
    db.close()

    # Login
    login_resp = client.post("/api/auth/login", json={"email": "logoutuser@testsecurity.com", "password": "Password123!"})
    tokens = login_resp.json()
    access = tokens["access_token"]
    refresh = tokens["refresh_token"]

    # Logout
    logout_resp = client.post("/api/auth/logout", json={"refresh_token": refresh}, headers={"Authorization": f"Bearer {access}"})
    assert logout_resp.status_code == 200

    # Attempting to refresh with revoked token must fail with 401
    ref_resp = client.post("/api/auth/refresh", json={"refresh_token": refresh})
    assert ref_resp.status_code == 401
    assert "revoked or expired" in ref_resp.json()["detail"].lower()


def test_04_logout_all_devices():
    """Verify logout-all revokes all active refresh sessions for the user."""
    db = SessionLocal()
    user = User(
        name="LogoutAll Test User",
        email="logoutall@testsecurity.com",
        password_hash=get_password_hash("Password123!"),
        is_active=True,
        email_verified=True
    )
    db.add(user)
    db.commit()
    db.close()

    # Create 2 separate sessions (Device 1 & Device 2)
    s1 = client.post("/api/auth/login", json={"email": "logoutall@testsecurity.com", "password": "Password123!"}).json()
    s2 = client.post("/api/auth/login", json={"email": "logoutall@testsecurity.com", "password": "Password123!"}).json()

    # Logout from all devices using s1 access token
    logout_all_resp = client.post("/api/auth/logout-all", headers={"Authorization": f"Bearer {s1['access_token']}"})
    assert logout_all_resp.status_code == 200

    # Both refresh tokens must now be rejected
    r1 = client.post("/api/auth/refresh", json={"refresh_token": s1["refresh_token"]})
    r2 = client.post("/api/auth/refresh", json={"refresh_token": s2["refresh_token"]})
    assert r1.status_code == 401
    assert r2.status_code == 401


def test_05_email_verification_flow():
    """Email registration stays unauthenticated until its one-time OTP is verified."""
    reg_resp = client.post("/api/auth/register", json={
        "name": "Verify Me User",
        "email": "verifyme@testsecurity.com",
        "password": "Password123!"
    })
    assert reg_resp.status_code == 200
    data = reg_resp.json()
    assert data["verification_required"] is True
    assert "access_token" not in data
    assert "refresh_token" not in data
    unverified_login = client.post("/api/auth/login", json={
        "email": "verifyme@testsecurity.com",
        "password": "Password123!",
    })
    assert unverified_login.status_code == 403
    assert "verify your email" in unverified_login.json()["detail"].lower()

    db = SessionLocal()
    user = db.query(User).filter(User.email == "verifyme@testsecurity.com").first()
    assert user is not None
    assert user.email_verified is False
    assert user.last_login is None
    assert db.query(RefreshTokenSession).filter(
        RefreshTokenSession.user_id == user.id
    ).count() == 0
    token_rec = db.query(AuthSecurityToken).filter(
        AuthSecurityToken.email == "verifyme@testsecurity.com",
        AuthSecurityToken.token_type == "email_verification"
    ).first()
    assert token_rec is not None
    assert token_rec.otp_code is None
    db.close()
    otp_code = app.state.sent_otps[("verifyme@testsecurity.com", "email_verification")]

    v_resp = client.post("/api/auth/verify-email", json={"email": "verifyme@testsecurity.com", "otp": otp_code})
    assert v_resp.status_code == 200
    assert "verified successfully" in v_resp.json()["message"].lower()

    db = SessionLocal()
    u = db.query(User).filter(User.email == "verifyme@testsecurity.com").first()
    assert u.email_verified is True
    db.close()
    assert client.post("/api/auth/login", json={
        "email": "verifyme@testsecurity.com",
        "password": "Password123!",
    }).status_code == 200


def test_unverified_user_cannot_use_access_or_refresh_tokens():
    email = "protectedotp@testsecurity.com"
    client.post("/api/auth/register", json={
        "name": "Protected OTP User",
        "email": email,
        "password": "Password123!",
    })

    db = SessionLocal()
    user = db.query(User).filter(User.email == email).first()
    access_token = create_access_token({"sub": str(user.id), "email": email})
    refresh_token = create_refresh_token({"sub": str(user.id)})
    create_refresh_token_session(
        db=db,
        user_id=user.id,
        refresh_token=refresh_token,
    )
    db.close()

    assert client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {access_token}"},
    ).status_code == 403
    assert client.post(
        "/api/auth/refresh",
        json={"refresh_token": refresh_token},
    ).status_code == 403


def test_06_forgot_password_and_otp_reset_flow():
    """Verify full forgot password, OTP verification, password reset, and session revocation."""
    db = SessionLocal()
    user = User(
        name="Forgot Pwd User",
        email="forgotpwd@testsecurity.com",
        password_hash=get_password_hash("OldPassword123!"),
        is_active=True,
        email_verified=True
    )
    db.add(user)
    db.commit()
    db.close()

    # 1. Login to get an active session
    s1 = client.post("/api/auth/login", json={"email": "forgotpwd@testsecurity.com", "password": "OldPassword123!"}).json()

    # 2. Request forgot password OTP
    forgot_resp = client.post("/api/auth/forgot-password", json={"email": "forgotpwd@testsecurity.com"})
    assert forgot_resp.status_code == 200

    # 3. OTP is sent through the mail service and only its hash is persisted.
    db = SessionLocal()
    token_rec = db.query(AuthSecurityToken).filter(
        AuthSecurityToken.email == "forgotpwd@testsecurity.com",
        AuthSecurityToken.token_type == "password_reset",
        AuthSecurityToken.is_used == False
    ).order_by(AuthSecurityToken.created_at.desc()).first()
    assert token_rec is not None
    assert token_rec.otp_code is None
    db.close()
    otp_code = app.state.sent_otps[("forgotpwd@testsecurity.com", "password_reset")]

    # 4. Verify OTP
    v_otp_resp = client.post("/api/auth/verify-reset-otp", json={"email": "forgotpwd@testsecurity.com", "otp": otp_code})
    assert v_otp_resp.status_code == 200
    reset_token = v_otp_resp.json()["reset_token"]

    # 5. Reset Password
    reset_resp = client.post("/api/auth/reset-password", json={
        "email": "forgotpwd@testsecurity.com",
        "reset_token": reset_token,
        "new_password": "NewPassword999!",
        "confirm_password": "NewPassword999!"
    })
    assert reset_resp.status_code == 200

    # 6. Old session refresh token must now be revoked
    r_old = client.post("/api/auth/refresh", json={"refresh_token": s1["refresh_token"]})
    assert r_old.status_code == 401

    # 7. Login with old password must fail
    old_login = client.post("/api/auth/login", json={"email": "forgotpwd@testsecurity.com", "password": "OldPassword123!"})
    assert old_login.status_code == 401

    # 8. Login with new password must succeed
    new_login = client.post("/api/auth/login", json={"email": "forgotpwd@testsecurity.com", "password": "NewPassword999!"})
    assert new_login.status_code == 200


def test_email_otp_expires_and_locks_after_five_incorrect_attempts():
    expired_email = "expiredotp@testsecurity.com"
    client.post("/api/auth/register", json={
        "name": "Expired OTP User",
        "email": expired_email,
        "password": "Password123!",
    })
    db = SessionLocal()
    expired_token = db.query(AuthSecurityToken).filter(
        AuthSecurityToken.email == expired_email,
        AuthSecurityToken.token_type == "email_verification",
    ).first()
    expired_token.expires_at = datetime.utcnow() - timedelta(seconds=1)
    db.commit()
    db.close()
    assert client.post("/api/auth/verify-email", json={
        "email": expired_email,
        "otp": app.state.sent_otps[(expired_email, "email_verification")],
    }).status_code == 400

    locked_email = "lockedotp@testsecurity.com"
    client.post("/api/auth/register", json={
        "name": "Locked OTP User",
        "email": locked_email,
        "password": "Password123!",
    })
    for _ in range(5):
        response = client.post("/api/auth/verify-email", json={
            "email": locked_email,
            "otp": "000000",
        })
        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid OTP code. Please check and try again."

    locked_response = client.post("/api/auth/verify-email", json={
        "email": locked_email,
        "otp": app.state.sent_otps[(locked_email, "email_verification")],
    })
    assert locked_response.status_code == 400
    assert "Maximum verification attempts" in locked_response.json()["detail"]


def test_resend_cooldown_invalidates_previous_code_and_otp_is_single_use():
    email = "resendotp@testsecurity.com"
    client.post("/api/auth/register", json={
        "name": "Resend OTP User",
        "email": email,
        "password": "Password123!",
    })
    original_code = app.state.sent_otps[(email, "email_verification")]
    unknown = client.post(
        "/api/auth/resend-verification",
        json={"email": "unknown-resend@testsecurity.com"},
    )
    cooldown = client.post("/api/auth/resend-verification", json={"email": email})
    assert unknown.status_code == cooldown.status_code == 200
    assert unknown.json() == cooldown.json()
    assert app.state.sent_otps[(email, "email_verification")] == original_code

    db = SessionLocal()
    original_token = db.query(AuthSecurityToken).filter(
        AuthSecurityToken.email == email,
        AuthSecurityToken.token_type == "email_verification",
    ).first()
    original_token.created_at = datetime.utcnow() - timedelta(seconds=61)
    db.commit()
    db.close()

    resend = client.post("/api/auth/resend-verification", json={"email": email})
    assert resend.status_code == 200
    replacement_code = app.state.sent_otps[(email, "email_verification")]
    assert replacement_code != original_code
    assert client.post("/api/auth/verify-email", json={
        "email": email,
        "otp": original_code,
    }).status_code == 400

    assert client.post("/api/auth/verify-email", json={
        "email": email,
        "otp": replacement_code,
    }).status_code == 200
    assert client.post("/api/auth/verify-email", json={
        "email": email,
        "otp": replacement_code,
    }).status_code == 400


def test_forgot_password_cooldown_does_not_disclose_account_existence():
    email = "reset-cooldown@testsecurity.com"
    db = SessionLocal()
    db.add(User(
        name="Reset Cooldown User",
        email=email,
        password_hash=get_password_hash("Password123!"),
        is_active=True,
        email_verified=True,
    ))
    db.commit()
    db.close()

    first_request = client.post("/api/auth/forgot-password", json={"email": email})
    assert first_request.status_code == 200
    original_code = app.state.sent_otps[(email, "password_reset")]

    unknown = client.post(
        "/api/auth/forgot-password",
        json={"email": "unknown-reset@testsecurity.com"},
    )
    cooldown = client.post("/api/auth/forgot-password", json={"email": email})
    assert unknown.status_code == cooldown.status_code == 200
    assert unknown.json() == cooldown.json()
    assert app.state.sent_otps[(email, "password_reset")] == original_code


def test_resend_api_acceptance_sends_registration_and_resend_emails(monkeypatch):
    email = "resendotp@testsecurity.com"
    accepted_messages = []
    monkeypatch.setenv("RESEND_API_KEY", "re_test_key_not_for_real_use")
    monkeypatch.setenv("MAIL_FROM", "onboarding@resend.dev")

    class AcceptedResponse:
        status = 201

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def accept_request(request, timeout):
        assert request.full_url == "https://api.resend.com/emails"
        assert timeout == 10
        accepted_messages.append(json.loads(request.data))
        return AcceptedResponse()

    monkeypatch.setattr(email_module, "urlopen", accept_request)
    resend_service = email_module.EmailService()
    monkeypatch.setattr(
        email_service, "send_verification_email", resend_service.send_verification_email
    )

    registration = client.post("/api/auth/register", json={
        "name": "Resend OTP User",
        "email": email,
        "password": "Password123!",
    })
    assert registration.status_code == 200
    assert "otp" not in registration.json()
    assert len(accepted_messages) == 1
    assert accepted_messages[0]["from"] == "onboarding@resend.dev"
    assert accepted_messages[0]["to"] == [email]

    db = SessionLocal()
    token = db.query(AuthSecurityToken).filter(
        AuthSecurityToken.email == email,
        AuthSecurityToken.token_type == "email_verification",
    ).one()
    assert token.otp_code is None
    token.created_at = datetime.utcnow() - timedelta(seconds=61)
    db.commit()
    db.close()

    resend = client.post("/api/auth/resend-verification", json={"email": email})
    assert resend.status_code == 200
    assert "otp" not in resend.json()
    assert len(accepted_messages) == 2
    assert accepted_messages[1]["from"] == "onboarding@resend.dev"
    assert accepted_messages[1]["to"] == [email]


def test_resend_recipient_restriction_is_reported_for_registration_and_resend(
    monkeypatch,
):
    email = "resend-restricted@testsecurity.com"
    monkeypatch.setenv("RESEND_API_KEY", "re_test_key_not_for_real_use")
    monkeypatch.setenv("MAIL_FROM", "onboarding@resend.dev")

    from urllib.error import HTTPError

    class AcceptedResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def reject_request(request, timeout):
        raise HTTPError(
            request.full_url,
            403,
            "Forbidden",
            {},
            io.BytesIO(
                b'{"name":"validation_error","message":"recipient is not allowed"}'
            ),
        )

    resend_service = email_module.EmailService()
    monkeypatch.setattr(email_module, "urlopen", reject_request)
    monkeypatch.setattr(
        email_service, "send_verification_email", resend_service.send_verification_email
    )

    registration = client.post("/api/auth/register", json={
        "name": "Restricted Resend User",
        "email": email,
        "password": "Password123!",
    })
    expected_detail = registration.json()["detail"]
    assert registration.status_code == 503
    assert "registered with the Resend account" in expected_detail
    assert "verified custom domain" in expected_detail
    assert "otp" not in registration.json()

    monkeypatch.setattr(email_module, "urlopen", lambda *_args, **_kwargs: AcceptedResponse())
    retry = client.post("/api/auth/resend-verification", json={"email": email})
    assert retry.status_code == 200

    db = SessionLocal()
    token = db.query(AuthSecurityToken).filter(
        AuthSecurityToken.email == email,
        AuthSecurityToken.token_type == "email_verification",
    ).one()
    token.created_at = datetime.utcnow() - timedelta(seconds=61)
    db.commit()
    db.close()

    monkeypatch.setattr(email_module, "urlopen", reject_request)
    resend = client.post("/api/auth/resend-verification", json={"email": email})
    assert resend.status_code == 503
    assert "verified custom domain" in resend.json()["detail"]


def test_failed_registration_email_leaves_account_retryable(monkeypatch):
    email = "retryemail@testsecurity.com"
    monkeypatch.setattr(email_service, "send_verification_email", lambda _email, _otp: False)
    response = client.post("/api/auth/register", json={
        "name": "Retry Email User",
        "email": email,
        "password": "Password123!",
    })
    assert response.status_code == 503
    assert "could not be sent" in response.json()["detail"]
    assert "access_token" not in response.json()

    db = SessionLocal()
    user = db.query(User).filter(User.email == email).first()
    assert user is not None
    assert user.email_verified is False
    assert db.query(AuthSecurityToken).filter(
        AuthSecurityToken.email == email,
        AuthSecurityToken.token_type == "email_verification",
    ).count() == 0
    db.close()

    monkeypatch.setattr(
        email_service,
        "send_verification_email",
        lambda target, otp: app.state.sent_otps.__setitem__(
            (target, "email_verification"), otp
        ) is None,
    )
    retry = client.post("/api/auth/resend-verification", json={"email": email})
    assert retry.status_code == 200
    assert client.post("/api/auth/verify-email", json={
        "email": email,
        "otp": app.state.sent_otps[(email, "email_verification")],
    }).status_code == 200


def test_mobile_account_registration_and_login_remain_supported():
    registration = client.post("/api/auth/register", json={
        "name": "Mobile Login User",
        "phone": "+15551234567",
        "password": "Password123!",
    })
    assert registration.status_code == 200
    assert "access_token" in registration.json()
    assert registration.json()["user"]["email_verified"] is True
    assert client.post("/api/auth/login", json={
        "phone": "+15551234567",
        "password": "Password123!",
    }).status_code == 200
