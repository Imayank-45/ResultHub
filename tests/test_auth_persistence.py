import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.auth_router import auth_router, email_service
from backend.db.database import Base, get_db, resolve_database_url
from backend.utils.rate_limiter import login_rate_limiter


@pytest.fixture
def auth_client(tmp_path, monkeypatch):
    database_path = tmp_path / "auth.sqlite"
    database_url = f"sqlite:///{database_path}"
    engine = create_engine(database_url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    state = {
        "engine": engine,
        "session_factory": sessionmaker(bind=engine),
        "sent_codes": {},
    }

    def override_get_db():
        db = state["session_factory"]()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(auth_router)
    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr(
        email_service,
        "send_verification_email",
        lambda email, otp: state["sent_codes"].__setitem__(email, otp) is None,
    )
    login_rate_limiter._failed_attempts.clear()

    with TestClient(app) as client:
        yield client, state, database_url

    app.dependency_overrides.clear()
    state["engine"].dispose()
    login_rate_limiter._failed_attempts.clear()


def test_signup_login_logout_duplicate_password_and_user_isolation(auth_client):
    client, state, _ = auth_client
    password = "SamePassword123!"

    first_signup = client.post(
        "/api/auth/register",
        json={"name": "First User", "email": "First@Example.com", "password": password},
    )
    second_signup = client.post(
        "/api/auth/register",
        json={"name": "Second User", "email": "second@example.com", "password": password},
    )
    assert first_signup.status_code == 200
    assert first_signup.json()["verification_required"] is True
    assert second_signup.status_code == 200

    assert client.post(
        "/api/auth/login",
        json={"email": "first@example.com", "password": password},
    ).status_code == 403
    assert client.post(
        "/api/auth/verify-email",
        json={
            "email": "first@example.com",
            "otp": state["sent_codes"]["first@example.com"],
        },
    ).status_code == 200
    assert client.post(
        "/api/auth/verify-email",
        json={
            "email": "second@example.com",
            "otp": state["sent_codes"]["second@example.com"],
        },
    ).status_code == 200

    first_login = client.post(
        "/api/auth/login",
        json={"email": "first@example.com", "password": password},
    )
    second_login = client.post(
        "/api/auth/login",
        json={"email": "second@example.com", "password": password},
    )
    assert first_login.status_code == 200
    assert second_login.status_code == 200
    assert first_login.json()["user"]["id"] != second_login.json()["user"]["id"]

    logout_response = client.post(
        "/api/auth/logout",
        json={"refresh_token": first_login.json()["refresh_token"]},
        headers={"Authorization": f"Bearer {first_login.json()['access_token']}"},
    )
    assert logout_response.status_code == 200
    assert client.post(
        "/api/auth/login",
        json={"email": "first@example.com", "password": password},
    ).status_code == 200

    duplicate_signup = client.post(
        "/api/auth/register",
        json={"name": "Duplicate User", "email": "FIRST@example.com", "password": password},
    )
    assert duplicate_signup.status_code == 200
    assert duplicate_signup.json() == first_signup.json()
    assert client.post(
        "/api/auth/login",
        json={"email": "first@example.com", "password": "WrongPassword123!"},
    ).status_code == 401


def test_account_persists_after_database_engine_restart(auth_client):
    client, state, database_url = auth_client
    password = "PersistentPassword123!"
    signup = client.post(
        "/api/auth/register",
        json={"name": "Persistent User", "email": "persist@example.com", "password": password},
    )
    assert signup.status_code == 200
    assert signup.json()["verification_required"] is True

    state["engine"].dispose()
    restarted_engine = create_engine(database_url, connect_args={"check_same_thread": False})
    state["engine"] = restarted_engine
    state["session_factory"] = sessionmaker(bind=restarted_engine)

    verification = client.post(
        "/api/auth/verify-email",
        json={
            "email": "persist@example.com",
            "otp": state["sent_codes"]["persist@example.com"],
        },
    )
    assert verification.status_code == 200

    login = client.post(
        "/api/auth/login",
        json={"email": "persist@example.com", "password": password},
    )
    assert login.status_code == 200
    assert login.json()["user"]["email"] == "persist@example.com"


def test_database_url_requires_durable_configuration_on_railway():
    with pytest.raises(RuntimeError, match="DATABASE_URL must be configured on Railway"):
        resolve_database_url({"RAILWAY_ENVIRONMENT": "production"})

    assert resolve_database_url(
        {"RAILWAY_ENVIRONMENT": "production", "DATABASE_URL": "postgres://user:pass@host/db"}
    ) == "postgresql://user:pass@host/db"

    assert resolve_database_url({}).startswith("sqlite:///")
