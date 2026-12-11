import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from typing import Callable, Optional
from fastapi import APIRouter, Depends, HTTPException, Request, status
import logging

logger = logging.getLogger("result_ai.auth_router")
from sqlalchemy import or_
from sqlalchemy.orm import Session
try:
    import user_agents
except ImportError:
    user_agents = None

from backend.db.database import get_db
from backend.db.models import User, LoginHistory, AuthSecurityToken
from backend.db.schemas import (
    LoginRequest,
    RegisterRequest,
    SendMobileOtpRequest,
    VerifyMobileOtpRequest,
    TokenResponse,
    RefreshTokenRequest,
    UserResponse,
    ProfileUpdateRequest,
    ChangePasswordRequest,
    ForgotPasswordRequest,
    FullUserMeResponse,
    LoginHistoryResponse,
    LogoutRequest,
    VerifyEmailRequest,
    ResendVerificationRequest,
    VerifyResetOtpRequest,
    VerifyResetOtpResponse,
    ResetPasswordRequest
)
from backend.db.auth import (
    verify_password,
    get_password_hash,
    validate_password_strength,
    create_access_token,
    create_refresh_token,
    create_refresh_token_session,
    verify_refresh_token_session,
    revoke_refresh_token_session,
    revoke_all_user_sessions,
    hash_token,
    decode_token,
    get_current_user,
    get_access_secret_key,
    REMEMBER_ME_ACCESS_TOKEN_EXPIRE_DAYS,
    ACCESS_TOKEN_EXPIRE_MINUTES
)
from backend.utils.rate_limiter import login_rate_limiter
from backend.utils.email_service import EmailDeliveryError, email_service

auth_router = APIRouter(prefix="/api/auth", tags=["Authentication"])

def parse_user_agent(request: Request):
    """Parse client IP address, Browser, and Operating System from request."""
    ip = login_rate_limiter.get_client_ip(request)
    ua_string = request.headers.get("User-Agent", "")
    browser_str = "Unknown Browser"
    os_str = "Unknown OS"

    if ua_string and user_agents is not None:
        try:
            ua = user_agents.parse(ua_string)
            browser_str = f"{ua.browser.family} {ua.browser.version_string}".strip()
            os_str = f"{ua.os.family} {ua.os.version_string}".strip()
        except Exception:
            browser_str = ua_string[:50]
    elif ua_string:
        browser_str = ua_string[:50]

    return ip, browser_str, os_str


def generate_otp_code() -> str:
    """Generate a cryptographically secure 6-digit numeric OTP code."""
    return f"{secrets.randbelow(900000) + 100000}"


def hash_otp_code(otp_code: str) -> str:
    """Hash low-entropy OTPs with a server-side key to prevent offline guessing."""
    return hmac.new(
        get_access_secret_key().encode("utf-8"),
        otp_code.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


OTP_EXPIRY = timedelta(minutes=10)
OTP_RESEND_COOLDOWN = timedelta(seconds=60)
MAX_OTP_ATTEMPTS = 5


def _store_email_otp(
    db: Session, user: User, token_type: str, otp_code: str
) -> AuthSecurityToken:
    db.query(AuthSecurityToken).filter(
        AuthSecurityToken.email == user.email,
        AuthSecurityToken.token_type == token_type,
    ).update(
        {AuthSecurityToken.is_used: True, AuthSecurityToken.otp_code: None},
        synchronize_session=False,
    )
    if token_type == "password_reset":
        db.query(AuthSecurityToken).filter(
            AuthSecurityToken.email == user.email,
            AuthSecurityToken.token_type == "password_reset_token",
        ).update(
            {AuthSecurityToken.is_used: True, AuthSecurityToken.otp_code: None},
            synchronize_session=False,
        )

    token = AuthSecurityToken(
        user_id=user.id,
        email=user.email,
        token_hash=hash_otp_code(otp_code),
        token_type=token_type,
        expires_at=datetime.utcnow() + OTP_EXPIRY,
        is_used=False,
        attempts=0,
    )
    db.add(token)
    db.commit()
    db.refresh(token)
    return token


def _otp_resend_cooldown_remaining(
    db: Session, email: str, token_type: str
) -> int:
    latest = (
        db.query(AuthSecurityToken)
        .filter(
            AuthSecurityToken.email == email,
            AuthSecurityToken.token_type == token_type,
        )
        .order_by(AuthSecurityToken.created_at.desc())
        .first()
    )
    if not latest:
        return 0

    elapsed = datetime.utcnow() - latest.created_at
    remaining = OTP_RESEND_COOLDOWN - elapsed
    if remaining.total_seconds() > 0:
        return int(remaining.total_seconds()) + 1
    return 0


def _check_otp_resend_cooldown(db: Session, email: str, token_type: str) -> None:
    seconds = _otp_resend_cooldown_remaining(db, email, token_type)
    if seconds:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Please wait {seconds} seconds before requesting another code.",
            headers={"Retry-After": str(seconds)},
        )


def _send_otp_or_remove(
    db: Session,
    token: AuthSecurityToken,
    sender: Callable[[str, str], bool],
    email: str,
    otp_code: str,
    failure_message: str,
) -> None:
    try:
        if sender(email, otp_code):
            return
        detail = failure_message
    except EmailDeliveryError as exc:
        detail = f"{failure_message} {exc}"

    db.delete(token)
    db.commit()
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=detail,
    )


@auth_router.post("/login", response_model=TokenResponse)
def login(login_req: LoginRequest, request: Request, db: Session = Depends(get_db)):
    """Authenticate user with rate-limiting, record login history, and issue refresh token session."""
    # 1. Rate limiter check (5 failed attempts per minute per IP)
    login_rate_limiter.check_rate_limit(request)

    identifier = (login_req.email or login_req.phone or "").strip()
    clean_identifier = identifier.lower()
    phone_digits = "".join(filter(str.isdigit, identifier))

    user = None
    if "@" in clean_identifier:
        user = db.query(User).filter(User.email == clean_identifier).first()
    else:
        # Search by email or phone
        query = db.query(User)
        filters = [User.email == clean_identifier, User.phone == clean_identifier]
        if len(phone_digits) >= 8:
            filters.append(User.phone.endswith(phone_digits[-10:]))
        user = query.filter(or_(*filters)).first()
    
    if not user or not verify_password(login_req.password, user.password_hash):
        login_rate_limiter.record_failed_attempt(request)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email/mobile or password. Please check your credentials and try again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
        
    if not user.is_active:
        login_rate_limiter.record_failed_attempt(request)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is deactivated. Please contact administrator."
        )

    if not user.email_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Please verify your email address before signing in.",
        )

    # Reset rate limiter failed attempts on success
    login_rate_limiter.reset_failed_attempts(request)

    ip, browser, os_name = parse_user_agent(request)

    # Record login history
    login_history = LoginHistory(
        user_id=user.id,
        login_time=datetime.utcnow(),
        ip_address=ip,
        browser=browser,
        os=os_name
    )
    db.add(login_history)

    # Update user's last_login timestamp
    user.last_login = datetime.utcnow()
    db.commit()
    db.refresh(user)

    # Calculate token duration based on Remember Me
    access_delta = timedelta(days=REMEMBER_ME_ACCESS_TOKEN_EXPIRE_DAYS) if login_req.remember_me else timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    refresh_delta = timedelta(days=14)

    access_token = create_access_token(data={"sub": str(user.id), "email": user.email}, expires_delta=access_delta)
    refresh_token = create_refresh_token(data={"sub": str(user.id)}, expires_delta=refresh_delta)

    # Create server-side session in database
    create_refresh_token_session(
        db=db,
        user_id=user.id,
        refresh_token=refresh_token,
        ip_address=ip,
        user_agent=f"{browser} ({os_name})",
        expires_delta=refresh_delta
    )

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        user=UserResponse.model_validate(user)
    )


@auth_router.post("/send-mobile-otp")
def send_mobile_otp(req: SendMobileOtpRequest, db: Session = Depends(get_db)):
    """Generate and dispatch a 6-digit verification code to the provided mobile number."""
    phone_clean = req.phone.strip()
    target_email = f"{phone_clean}@mobile.resultai"
    _check_otp_resend_cooldown(db, target_email, "mobile_verification")
    otp_code = generate_otp_code()

    db.query(AuthSecurityToken).filter(
        AuthSecurityToken.email == target_email,
        AuthSecurityToken.token_type == "mobile_verification",
    ).update(
        {AuthSecurityToken.is_used: True, AuthSecurityToken.otp_code: None},
        synchronize_session=False,
    )
    auth_token = AuthSecurityToken(
        email=target_email,
        token_hash=hash_otp_code(otp_code),
        token_type="mobile_verification",
        expires_at=datetime.utcnow() + OTP_EXPIRY,
        is_used=False,
        attempts=0,
    )
    db.add(auth_token)
    db.commit()

    logger.info(f"[SMS OTP SERVICE] Verification OTP sent to {phone_clean}")
    return {"message": f"Verification code sent to {phone_clean}"}


@auth_router.post("/verify-mobile-otp")
def verify_mobile_otp(req: VerifyMobileOtpRequest, db: Session = Depends(get_db)):
    """Verify 6-digit mobile OTP code."""
    phone_clean = req.phone.strip()
    clean_otp = req.otp.strip()
    target_email = f"{phone_clean}@mobile.resultai"

    token_rec = (
        db.query(AuthSecurityToken)
        .filter(
            AuthSecurityToken.email == target_email,
            AuthSecurityToken.token_type == "mobile_verification",
            AuthSecurityToken.is_used == False
        )
        .with_for_update()
        .order_by(AuthSecurityToken.created_at.desc())
        .first()
    )

    if not token_rec or token_rec.expires_at < datetime.utcnow():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verification OTP code is invalid or has expired. Please request a new code."
        )

    if token_rec.attempts >= MAX_OTP_ATTEMPTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Maximum verification attempts exceeded. Please request a new code."
        )

    if not hmac.compare_digest(token_rec.token_hash, hash_otp_code(clean_otp)):
        token_rec.attempts += 1
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid OTP code. Please check and try again."
        )

    token_rec.is_used = True
    db.commit()
    return {"message": "Mobile number verified successfully!"}


@auth_router.post("/register")
def register_user(req: RegisterRequest, request: Request, db: Session = Depends(get_db)):
    """Register an account and require email verification before issuing email-account tokens."""
    raw_email = req.email.lower().strip() if req.email else ""
    raw_phone = req.phone.strip() if req.phone else ""

    if not raw_email and not raw_phone:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Either email address or mobile number is required to register."
        )

    # Keep email registration responses uniform so the endpoint cannot confirm
    # whether an address already has an account.
    if raw_email and db.query(User).filter(User.email == raw_email).first():
        return {
            "message": (
                "If an account can be created with this email, check your inbox "
                "for a verification code. Existing users can return to sign in."
            ),
            "email": raw_email,
            "verification_required": True,
        }
    if raw_phone and db.query(User).filter(User.phone == raw_phone).first():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Account already exists. Try signing in instead."
        )

    if len(req.name.strip()) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Full name must be at least 2 characters long."
        )

    validate_password_strength(req.password)

    clean_email = raw_email if raw_email else f"{raw_phone}@mobile.resultai"

    new_user = User(
        name=req.name.strip(),
        email=clean_email,
        password_hash=get_password_hash(req.password),
        phone=raw_phone if raw_phone else None,
        is_active=True,
        email_verified=not bool(raw_email)
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)

    # Record login history for newly registered user
    ip, browser, os_name = parse_user_agent(request)
    login_history = LoginHistory(
        user_id=new_user.id,
        login_time=datetime.utcnow(),
        ip_address=ip,
        browser=browser,
        os=os_name
    )
    db.add(login_history)
    db.commit()

    if raw_email:
        otp_code = generate_otp_code()
        token = _store_email_otp(db, new_user, "email_verification", otp_code)
        _send_otp_or_remove(
            db,
            token,
            email_service.send_verification_email,
            clean_email,
            otp_code,
            "Your account was created, but the verification email could not be sent. Please request a new code.",
        )
        return {
            "message": (
                "If an account can be created with this email, check your inbox "
                "for a verification code. Existing users can return to sign in."
            ),
            "email": clean_email,
            "verification_required": True,
        }

    access_delta = timedelta(days=REMEMBER_ME_ACCESS_TOKEN_EXPIRE_DAYS)
    refresh_delta = timedelta(days=14)

    access_token = create_access_token(data={"sub": str(new_user.id), "email": new_user.email}, expires_delta=access_delta)
    refresh_token = create_refresh_token(data={"sub": str(new_user.id)}, expires_delta=refresh_delta)

    create_refresh_token_session(
        db=db,
        user_id=new_user.id,
        refresh_token=refresh_token,
        ip_address=ip,
        user_agent=f"{browser} ({os_name})",
        expires_delta=refresh_delta
    )

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        user=UserResponse.model_validate(new_user)
    )


@auth_router.post("/logout")
def logout(logout_req: Optional[LogoutRequest] = None, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Log out active session, revoke refresh token in DB, and record logout time."""
    if logout_req and logout_req.refresh_token:
        revoke_refresh_token_session(db, logout_req.refresh_token)

    latest_history = (
        db.query(LoginHistory)
        .filter(LoginHistory.user_id == current_user.id, LoginHistory.logout_time.is_(None))
        .order_by(LoginHistory.login_time.desc())
        .first()
    )
    if latest_history:
        latest_history.logout_time = datetime.utcnow()
        db.commit()

    return {"message": "Logged out successfully."}


@auth_router.post("/logout-all")
def logout_all_devices(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Revoke all active refresh token sessions for current user across all devices."""
    count = revoke_all_user_sessions(db, current_user.id)
    return {"message": f"Successfully logged out from all devices. Revoked {count} active sessions."}


@auth_router.post("/refresh")
def refresh_token(req: RefreshTokenRequest, db: Session = Depends(get_db)):
    """Exchange a valid and unrevoked refresh token for new access and refresh tokens."""
    session = verify_refresh_token_session(db, req.refresh_token)
    user = db.query(User).filter(User.id == session.user_id).first()

    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid user or inactive account.")
    if not user.email_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Please verify your email address before signing in.",
        )

    # Revoke previous refresh token session (token rotation)
    session.is_revoked = True
    db.commit()

    # Issue fresh tokens
    new_access_token = create_access_token(data={"sub": str(user.id), "email": user.email})
    new_refresh_token = create_refresh_token(data={"sub": str(user.id)})

    # Persist new refresh token session
    create_refresh_token_session(
        db=db,
        user_id=user.id,
        refresh_token=new_refresh_token,
        ip_address=session.ip_address,
        user_agent=session.user_agent
    )

    return {
        "access_token": new_access_token,
        "refresh_token": new_refresh_token,
        "token_type": "bearer",
        "user": UserResponse.model_validate(user)
    }


@auth_router.post("/verify-email")
def verify_email(req: VerifyEmailRequest, db: Session = Depends(get_db)):
    """Verify user email address using OTP code."""
    clean_email = req.email.lower().strip()
    clean_otp = req.otp.strip()

    token_rec = (
        db.query(AuthSecurityToken)
        .filter(
            AuthSecurityToken.email == clean_email,
            AuthSecurityToken.token_type == "email_verification",
            AuthSecurityToken.is_used == False
        )
        .with_for_update()
        .order_by(AuthSecurityToken.created_at.desc())
        .first()
    )

    if not token_rec or token_rec.expires_at < datetime.utcnow():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verification OTP code is invalid or has expired. Please request a new code."
        )

    if token_rec.attempts >= MAX_OTP_ATTEMPTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Maximum verification attempts exceeded. Please request a new code."
        )

    if not hmac.compare_digest(token_rec.token_hash, hash_otp_code(clean_otp)):
        token_rec.attempts += 1
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid OTP code. Please check and try again."
        )

    user = (
        db.query(User)
        .filter(User.email == clean_email)
        .first()
    )
    if not user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verification OTP code is invalid or has expired. Please request a new code.",
        )

    token_rec.is_used = True
    user.email_verified = True

    db.commit()

    return {"message": "Email address verified successfully!"}


@auth_router.post("/resend-verification")
def resend_verification(req: ResendVerificationRequest, db: Session = Depends(get_db)):
    """Resend email verification OTP."""
    clean_email = req.email.lower().strip()
    user = (
        db.query(User)
        .filter(User.email == clean_email)
        .with_for_update()
        .first()
    )

    if user and not user.email_verified:
        if not _otp_resend_cooldown_remaining(
            db, clean_email, "email_verification"
        ):
            otp_code = generate_otp_code()
            token = _store_email_otp(db, user, "email_verification", otp_code)
            _send_otp_or_remove(
                db,
                token,
                email_service.send_verification_email,
                clean_email,
                otp_code,
                "The verification email could not be sent. Please try again.",
            )

    return {
        "message": (
            "If an unverified account with that email exists, check your inbox for a "
            "verification email. Final delivery "
            "status is available in the Resend dashboard."
        )
    }


@auth_router.post("/forgot-password")
def forgot_password(req: ForgotPasswordRequest, db: Session = Depends(get_db)):
    """Request password reset OTP code via email or mobile."""
    identifier = (req.email or req.phone or "").strip()
    clean_identifier = identifier.lower()

    user = None
    if "@" in clean_identifier:
        user = (
            db.query(User)
            .filter(User.email == clean_identifier)
            .with_for_update()
            .first()
        )
    else:
        user = (
            db.query(User)
            .filter(or_(User.email == clean_identifier, User.phone == clean_identifier))
            .with_for_update()
            .first()
        )

    if user and user.is_active:
        if user.email and not user.email.endswith("@mobile.resultai"):
            if not _otp_resend_cooldown_remaining(
                db, user.email, "password_reset"
            ):
                otp_code = generate_otp_code()
                token = _store_email_otp(db, user, "password_reset", otp_code)
                _send_otp_or_remove(
                    db,
                    token,
                    email_service.send_password_reset_email,
                    user.email,
                    otp_code,
                    "The password reset email could not be sent. Please try again.",
                )

    return {
        "message": (
            "If an account with that email/mobile exists, check your inbox for "
            "password reset instructions. Final delivery status is available in Resend."
        )
    }


@auth_router.post("/verify-reset-otp", response_model=VerifyResetOtpResponse)
def verify_reset_otp(req: VerifyResetOtpRequest, db: Session = Depends(get_db)):
    """Verify 6-digit password reset OTP code and issue single-use reset token."""
    identifier = (req.email or req.phone or "").strip().lower()
    clean_otp = req.otp.strip()

    user = db.query(User).filter(or_(User.email == identifier, User.phone == identifier)).first()
    target_email = user.email if user else identifier

    token_rec = (
        db.query(AuthSecurityToken)
        .filter(
            AuthSecurityToken.email == target_email,
            AuthSecurityToken.token_type == "password_reset",
            AuthSecurityToken.is_used == False
        )
        .with_for_update()
        .order_by(AuthSecurityToken.created_at.desc())
        .first()
    )

    if not token_rec or token_rec.expires_at < datetime.utcnow():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password reset OTP is invalid or has expired. Please request a new code."
        )

    if token_rec.attempts >= MAX_OTP_ATTEMPTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Maximum attempts exceeded. Please request a new OTP code."
        )

    if not hmac.compare_digest(token_rec.token_hash, hash_otp_code(clean_otp)):
        token_rec.attempts += 1
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid OTP code. Please check and try again."
        )

    # Generate single-use reset token for reset password request
    reset_token = secrets.token_hex(32)
    reset_token_hash = hash_token(reset_token)

    reset_sec_token = AuthSecurityToken(
        user_id=token_rec.user_id,
        email=target_email,
        token_hash=reset_token_hash,
        token_type="password_reset_token",
        expires_at=datetime.utcnow() + OTP_EXPIRY,
        is_used=False
    )
    token_rec.is_used = True
    db.add(reset_sec_token)
    db.commit()

    return VerifyResetOtpResponse(
        message="OTP verified successfully. You may now reset your password.",
        reset_token=reset_token
    )


@auth_router.post("/reset-password")
def reset_password(req: ResetPasswordRequest, db: Session = Depends(get_db)):
    """Reset user password, invalidate reset token, and revoke all active sessions across devices."""
    identifier = (req.email or req.phone or "").strip().lower()
    reset_token_hash = hash_token(req.reset_token.strip())

    user = db.query(User).filter(or_(User.email == identifier, User.phone == identifier)).first()
    target_email = user.email if user else identifier

    token_rec = (
        db.query(AuthSecurityToken)
        .filter(
            AuthSecurityToken.email == target_email,
            AuthSecurityToken.token_hash == reset_token_hash,
            AuthSecurityToken.token_type == "password_reset_token",
            AuthSecurityToken.is_used == False
        )
        .first()
    )

    if not token_rec or token_rec.expires_at < datetime.utcnow():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password reset session is invalid or has expired. Please start over."
        )

    if req.new_password != req.confirm_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password and confirmation do not match."
        )

    validate_password_strength(req.new_password)

    if not user:
        user = db.query(User).filter(User.id == token_rec.user_id).first()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")

    user.password_hash = get_password_hash(req.new_password)
    token_rec.is_used = True
    db.commit()

    revoke_all_user_sessions(db, user.id)

    return {"message": "Password updated successfully ✓"}





@auth_router.get("/me", response_model=FullUserMeResponse)
def get_me(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Return authenticated user profile and recent 10 login histories."""
    recent_history = (
        db.query(LoginHistory)
        .filter(LoginHistory.user_id == current_user.id)
        .order_by(LoginHistory.login_time.desc())
        .limit(10)
        .all()
    )
    
    return FullUserMeResponse(
        user=UserResponse.model_validate(current_user),
        recent_login_history=[LoginHistoryResponse.model_validate(h) for h in recent_history]
    )


@auth_router.put("/profile", response_model=UserResponse)
def update_profile(
    profile_data: ProfileUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update name, phone, or profile picture for current user."""
    if profile_data.name is not None and profile_data.name.strip():
        current_user.name = profile_data.name.strip()
    if profile_data.phone is not None:
        current_user.phone = profile_data.phone.strip()
    if profile_data.profile_image is not None:
        current_user.profile_image = profile_data.profile_image

    db.commit()
    db.refresh(current_user)
    return UserResponse.model_validate(current_user)


@auth_router.put("/change-password")
def change_password(
    req: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Change current user's password and revoke active sessions."""
    if not verify_password(req.current_password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect."
        )

    if req.new_password != req.confirm_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password and confirmation do not match."
        )

    validate_password_strength(req.new_password)

    current_user.password_hash = get_password_hash(req.new_password)
    db.commit()

    # Revoke sessions
    revoke_all_user_sessions(db, current_user.id)

    return {"message": "Password changed successfully. Please log in again."}


@auth_router.delete("/login-history/{history_id}")
def delete_login_history_item(
    history_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Delete a single login history record for current user."""
    item = (
        db.query(LoginHistory)
        .filter(LoginHistory.id == history_id, LoginHistory.user_id == current_user.id)
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="Login history entry not found.")

    db.delete(item)
    db.commit()
    return {"message": "Login history entry deleted successfully."}


@auth_router.delete("/login-history")
def clear_login_history(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Clear all login history records for current user."""
    db.query(LoginHistory).filter(LoginHistory.user_id == current_user.id).delete()
    db.commit()
    return {"message": "All login history records cleared successfully."}
