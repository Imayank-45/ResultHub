from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.db.database import Base
from backend.db.models import MidSemSession, MidSemSubject, MidSemStudentMarks, User
from backend.mid_sem_router import (
    MarkAbsentRequest,
    ResetMarksRequest,
    mark_students_absent,
    reset_student_marks,
    resolve_students,
)


def test_reset_marks_endpoint():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    try:
        user = User(
            name="Reset Test User",
            email="reset-test@example.test",
            password_hash="not-used",
            is_active=True,
            email_verified=True,
        )
        db.add(user)
        db.flush()
        subject = MidSemSubject(
            branch="CS",
            semester="III",
            program="B.Tech.",
            subject_code="CS301",
            subject_name="Test subject",
            mst1_max=10,
            mst2_max=10,
            total_max=20,
            is_active=True,
            mst_enabled=True,
        )
        session = MidSemSession(
            user_id=user.id,
            academic_session="Jan - Jun 2026",
            year="2nd Year",
            semester="III",
            branch="CS",
            program="B.Tech.",
            roll_prefix="0105CS2410",
            roll_start=1,
            roll_end=5,
        )
        db.add_all([subject, session])
        db.commit()

        resolve_students(
            session_id=session.id,
            prefix="0105CS2410",
            start=1,
            end=5,
            branch="CS",
            semester="III",
            program="B.Tech.",
            current_user=user,
            db=db,
        )
        mark_students_absent(
            MarkAbsentRequest(
                session_id=session.id,
                enrollment_numbers=["0105CS241001"],
                absence_type="both",
            ),
            current_user=user,
            db=db,
        )
        assert db.query(MidSemStudentMarks).filter(
            MidSemStudentMarks.session_id == session.id,
            MidSemStudentMarks.enrollment_no == "0105CS241001",
        ).count() == 1

        result = reset_student_marks(
            ResetMarksRequest(
                session_id=session.id,
                enrollment_numbers=["0105CS241001"],
            ),
            current_user=user,
            db=db,
        )
        assert result["count"] == 1
        assert db.query(MidSemStudentMarks).filter(
            MidSemStudentMarks.session_id == session.id,
            MidSemStudentMarks.enrollment_no == "0105CS241001",
        ).count() == 0
    finally:
        db.close()
        engine.dispose()
