import os
import sys

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from backend.db import auth
from backend.db.database import Base, get_db
from backend.db.models import MidSemSession, MidSemStudentMarks, MidSemSubject, User
from backend.mid_sem_router import router as mid_sem_router


@pytest.fixture
def mid_sem_client(monkeypatch):
    monkeypatch.setattr(auth, "SECRET_KEY", "mid-sem-test-access-key")
    monkeypatch.setattr(auth, "REFRESH_SECRET_KEY", "mid-sem-test-refresh-key")
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    test_session = sessionmaker(bind=engine)

    app = FastAPI()
    app.include_router(mid_sem_router, prefix="/api/mid-sem")

    def override_get_db():
        db = test_session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with test_session() as db:
        owner = User(
            name="Owner",
            email="owner@example.test",
            password_hash="not-used",
            is_active=True,
            email_verified=True,
        )
        other = User(
            name="Other",
            email="other@example.test",
            password_hash="not-used",
            is_active=True,
            email_verified=True,
        )
        db.add_all([owner, other])
        db.commit()
        session = MidSemSession(
            user_id=owner.id,
            academic_session="Jan - Jun 2026",
            year="2nd Year",
            semester="IV",
            branch="CS",
            program="B.Tech.",
            roll_prefix="0105CS2410",
            roll_start=1,
            roll_end=1,
        )
        legacy_session = MidSemSession(
            user_id=None,
            academic_session="Legacy",
            year="2nd Year",
            semester="IV",
            branch="CS",
            program="B.Tech.",
            roll_prefix="0105CS2410",
            roll_start=1,
            roll_end=1,
        )
        subject = MidSemSubject(
            branch="CS",
            semester="IV",
            program="B.Tech.",
            subject_code="CS401",
            subject_name="Test subject",
            mst1_max=10,
            mst2_max=10,
            total_max=20,
            is_active=True,
            mst_enabled=True,
        )
        db.add_all([session, legacy_session, subject])
        db.commit()
        mark = MidSemStudentMarks(
            session_id=session.id,
            enrollment_no="0105CS241001",
            subject_id=subject.id,
            mst1_marks=7,
            mst2_marks=8,
            total_marks=15,
            status="SAVED",
        )
        db.add(mark)
        db.commit()
        owner_id, other_id = owner.id, other.id
        session_id, legacy_id, subject_id = session.id, legacy_session.id, subject.id

    def bearer(user_id):
        return {"Authorization": f"Bearer {auth.create_access_token({'sub': str(user_id)})}"}

    with TestClient(app) as client:
        yield client, test_session, bearer, owner_id, other_id, session_id, legacy_id, subject_id

    app.dependency_overrides.clear()
    engine.dispose()


def test_mid_sem_rejects_anonymous_and_hides_non_owned_and_legacy_sessions(mid_sem_client):
    client, _, bearer, owner_id, _, session_id, legacy_id, _ = mid_sem_client
    url = f"/api/mid-sem/resolve-students?session_id={session_id}&prefix=0105CS2410&start=1&end=1&branch=CS&semester=IV"

    assert client.get(url).status_code == 401
    assert client.get(url, headers=bearer(owner_id)).status_code == 200
    assert client.get(url, headers=bearer(owner_id)).json()["students"][0]["marks"]["CS401"]["mst1"] == 7
    assert client.get(f"{url}&fresh=true", headers=bearer(owner_id)).status_code == 200
    with mid_sem_client[1]() as db:
        assert db.query(MidSemStudentMarks).filter(
            MidSemStudentMarks.session_id == session_id
        ).one().mst1_marks == 7

    legacy_url = url.replace(f"session_id={session_id}", f"session_id={legacy_id}")
    assert client.get(legacy_url, headers=bearer(owner_id)).status_code == 404


def test_mid_sem_blocks_cross_user_mark_reads_exports_and_mutations(mid_sem_client):
    client, session_factory, bearer, _, other_id, session_id, _, subject_id = mid_sem_client
    headers = bearer(other_id)
    resolve_url = f"/api/mid-sem/resolve-students?session_id={session_id}&prefix=0105CS2410&start=1&end=1&branch=CS&semester=IV"

    assert client.get(resolve_url, headers=headers).status_code == 404
    assert client.post(f"/api/mid-sem/sessions/{session_id}/generate-excel", headers=headers).status_code == 404
    assert client.post(f"/api/mid-sem/sessions/{session_id}/generate-pdf", headers=headers).status_code == 404
    assert client.post(
        "/api/mid-sem/marks",
        headers=headers,
        json={
            "session_id": session_id,
            "enrollment_no": "0105CS241001",
            "marks": [{"subject_id": subject_id, "mst1_marks": 1, "mst2_marks": 1}],
        },
    ).status_code == 404
    assert client.post(
        "/api/mid-sem/reset-marks",
        headers=headers,
        json={"session_id": session_id, "enrollment_numbers": []},
    ).status_code == 404
    assert client.post(
        "/api/mid-sem/reset-marks",
        json={"session_id": session_id, "enrollment_numbers": []},
    ).status_code == 401
    assert client.post(
        "/api/mid-sem/mark-absent",
        headers=headers,
        json={
            "session_id": session_id,
            "enrollment_numbers": ["0105CS241001"],
            "absence_type": "both",
        },
    ).status_code == 404
    assert client.post(
        "/api/mid-sem/batch-marks",
        headers=headers,
        json={
            "session_id": session_id,
            "records": [
                {
                    "session_id": session_id,
                    "enrollment_no": "0105CS241001",
                    "marks": [{"subject_id": subject_id, "mst1_marks": 1, "mst2_marks": 1}],
                }
            ],
        },
    ).status_code == 404

    with session_factory() as db:
        mark = db.query(MidSemStudentMarks).filter(
            MidSemStudentMarks.session_id == session_id
        ).one()
        assert mark.mst1_marks == 7
        assert mark.mst2_marks == 8


def test_mid_sem_subject_configuration_writes_require_authentication(mid_sem_client):
    client, _, _, _, _, _, _, _ = mid_sem_client
    response = client.post(
        "/api/mid-sem/subjects",
        json={
            "branch": "CS",
            "semester": "IV",
            "program": "B.Tech.",
            "subject_code": "CS402",
            "subject_name": "Another subject",
            "mst1_max": 10,
            "mst2_max": 10,
            "display_order": 2,
            "mst_enabled": True,
            "is_elective": False,
            "is_active": True,
        },
    )
    assert response.status_code == 401


def test_jwt_creation_fails_when_required_secret_is_missing(monkeypatch):
    monkeypatch.setattr(auth, "SECRET_KEY", None)
    monkeypatch.setattr(auth, "REFRESH_SECRET_KEY", None)

    with pytest.raises(RuntimeError, match="JWT_SECRET_KEY is required"):
        auth.create_access_token({"sub": "1"})
    with pytest.raises(RuntimeError, match="JWT_REFRESH_SECRET_KEY is required"):
        auth.create_refresh_token({"sub": "1"})
