import asyncio
import io
import json
import threading
import time
import uuid

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import backend.server as server
from backend.db.auth import create_access_token, get_password_hash
from backend.db.database import Base, SessionLocal, engine
from backend.db.models import ScrapeJob, ScrapeJobHistory, User


client = TestClient(server.app)


def test_web_logger_interleaved_partial_writes_stay_with_their_job():
    logger = server.WebLogger(io.StringIO())
    runner_a = server.ScrapeJobRunner(
        prefix="A", start=1, end=1, pad=1, sem=None, program="B.Tech.",
        user_id=101, job_id="JOB-log-a",
    )
    runner_b = server.ScrapeJobRunner(
        prefix="B", start=1, end=1, pad=1, sem=None, program="B.Tech.",
        user_id=202, job_id="JOB-log-b",
    )
    rendezvous = threading.Barrier(2)

    def write_job_log(runner, label):
        token = server._current_job_runner.set(runner)
        try:
            logger.write(f"{label} partial-")
            rendezvous.wait(timeout=5)
            logger.write("complete\n")
            logger.write(f"{label} trailing")
            runner.flush_log_buffer()
        finally:
            server._current_job_runner.reset(token)

    threads = [
        threading.Thread(target=write_job_log, args=(runner_a, "USER-A")),
        threading.Thread(target=write_job_log, args=(runner_b, "USER-B")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()

    events = []
    while not server.update_queue.empty():
        event = server.update_queue.get_nowait()
        if event.get("job_id") in {runner_a.job_id, runner_b.job_id}:
            events.append(event)

    assert {(event["user_id"], event["job_id"], event["message"]) for event in events} == {
        (101, runner_a.job_id, "USER-A partial-complete"),
        (101, runner_a.job_id, "USER-A trailing"),
        (202, runner_b.job_id, "USER-B partial-complete"),
        (202, runner_b.job_id, "USER-B trailing"),
    }
    assert runner_a.logs == ["USER-A partial-complete", "USER-A trailing"]
    assert runner_b.logs == ["USER-B partial-complete", "USER-B trailing"]


@pytest.fixture
def users():
    Base.metadata.create_all(bind=engine)
    suffix = uuid.uuid4().hex
    db = SessionLocal()
    user_a = User(
        name="Scrape Isolation A",
        email=f"scrape-a-{suffix}@test.example",
        password_hash=get_password_hash("Password123!"),
        is_active=True,
    )
    user_b = User(
        name="Scrape Isolation B",
        email=f"scrape-b-{suffix}@test.example",
        password_hash=get_password_hash("Password123!"),
        is_active=True,
    )
    db.add_all([user_a, user_b])
    db.commit()
    db.refresh(user_a)
    db.refresh(user_b)
    result = {
        "a_id": user_a.id,
        "b_id": user_b.id,
        "a_headers": {"Authorization": f"Bearer {create_access_token({'sub': str(user_a.id)})}"},
        "b_headers": {"Authorization": f"Bearer {create_access_token({'sub': str(user_b.id)})}"},
    }
    db.close()
    try:
        yield result
    finally:
        with server.runner_lock:
            for job_id, runner in list(server.scrape_runners.items()):
                if runner.user_id in (result["a_id"], result["b_id"]):
                    server.scrape_runners.pop(job_id, None)
        db = SessionLocal()
        db.query(ScrapeJob).filter(ScrapeJob.user_id.in_([result["a_id"], result["b_id"]])).delete(synchronize_session=False)
        db.query(ScrapeJobHistory).filter(ScrapeJobHistory.user_id.in_([result["a_id"], result["b_id"]])).delete(synchronize_session=False)
        db.query(User).filter(User.id.in_([result["a_id"], result["b_id"]])).delete(synchronize_session=False)
        db.commit()
        db.close()


def add_job(user_id, job_id, status="running", status_json=None, excel_file_path=None):
    db = SessionLocal()
    job = ScrapeJob(
        job_id=job_id,
        user_id=user_id,
        status=status,
        status_json=json.dumps(status_json or {"status": status, "job_id": job_id, "records": []}),
        excel_file_path=excel_file_path,
    )
    db.add(job)
    db.commit()
    db.close()
    return job


def add_history(user_id, job_id, excel_file_path=None):
    db = SessionLocal()
    row = ScrapeJobHistory(
        user_id=user_id,
        job_id=job_id,
        prefix="TEST",
        start_roll=1,
        end_roll=1,
        status="completed",
        excel_file_path=excel_file_path,
    )
    db.add(row)
    db.flush()
    history_id = row.id
    db.commit()
    db.close()
    return history_id


def test_user_jobs_are_private_and_downloads_are_owner_scoped(users, tmp_path, monkeypatch):
    job_id = f"JOB-{uuid.uuid4().hex}"
    user_roots = {
        users["a_id"]: tmp_path / "user-a",
        users["b_id"]: tmp_path / "user-b",
    }
    for root in user_roots.values():
        root.mkdir()
    output = user_roots[users["a_id"]] / "result.xlsx"
    output.write_bytes(b"test workbook bytes")
    monkeypatch.setattr(server, "user_job_directory", lambda user_id, job_id=None: str(user_roots[user_id]))
    add_job(users["a_id"], job_id, "completed", {"status": "completed", "job_id": job_id, "records": [{"enrollment": "TEST01"}]}, str(output))
    add_history(users["a_id"], job_id, str(output))

    owner_status = client.get("/api/scrape/status", params={"job_id": job_id}, headers=users["a_headers"])
    assert owner_status.status_code == 200
    assert owner_status.json()["records"] == [{"enrollment": "TEST01"}]

    assert client.get("/api/scrape/status", params={"job_id": job_id}, headers=users["b_headers"]).status_code == 404
    owner_download = client.get("/api/scrape/download", params={"job_id": job_id}, headers=users["a_headers"])
    assert owner_download.status_code == 200
    assert client.get("/api/scrape/download", params={"job_id": job_id}, headers=users["b_headers"]).status_code == 404
    assert client.get("/api/scrape/download", params={"path": str(output)}, headers=users["b_headers"]).status_code == 404

    marksheet_dir = user_roots[users["a_id"]] / "marksheets"
    marksheet_dir.mkdir()
    (marksheet_dir / "TEST01.pdf").write_bytes(b"test marksheet bytes")
    assert client.get("/api/scrape/download_pdf", params={"enrollment": "TEST01"}, headers=users["a_headers"]).status_code == 200
    assert client.get("/api/scrape/download_pdf", params={"enrollment": "TEST01"}, headers=users["b_headers"]).status_code == 404

    owner_history = client.get("/api/scrape/history", headers=users["a_headers"]).json()["history"]
    other_history = client.get("/api/scrape/history", headers=users["b_headers"]).json()["history"]
    assert [row["job_id"] for row in owner_history] == [job_id]
    assert all(row["job_id"] != job_id for row in other_history)


def test_missing_excel_download_is_rebuilt_from_owners_completed_job(users, tmp_path, monkeypatch):
    job_id = f"JOB-{uuid.uuid4().hex}"
    user_root = tmp_path / "users" / str(users["a_id"])
    monkeypatch.setattr(server, "user_job_directory", lambda user_id, job_id=None: str(
        user_root / "jobs" / job_id if job_id else user_root
    ))
    legacy_path = tmp_path / "previous-location" / "result.xlsx"
    status = {
        "status": "completed",
        "job_id": job_id,
        "records": [
            {
                "enrollment": "TEST01",
                "name": "Student One",
                "result": "PASS",
                "sgpa": 8.5,
                "cgpa": 8.2,
                "subjects": {"CS101": "A"},
            }
        ],
        "selected_fields": None,
    }
    add_job(
        users["a_id"],
        job_id,
        "completed",
        status,
        str(legacy_path),
    )
    add_history(users["a_id"], job_id, str(legacy_path))

    response = client.get(
        "/api/scrape/download",
        params={"job_id": job_id},
        headers=users["a_headers"],
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert response.content.startswith(b"PK")

    db = SessionLocal()
    job = db.query(ScrapeJob).filter(ScrapeJob.job_id == job_id).one()
    history = db.query(ScrapeJobHistory).filter(
        ScrapeJobHistory.job_id == job_id,
        ScrapeJobHistory.user_id == users["a_id"],
    ).one()
    assert job.excel_file_path == history.excel_file_path
    assert job.excel_file_path.startswith(str(user_root))
    db.close()


def test_scrape_history_deduplicates_jobs_per_user(users):
    job_id = f"JOB-{uuid.uuid4().hex}"
    add_history(users["a_id"], job_id)
    canonical_id = add_history(users["a_id"], job_id)
    add_history(users["b_id"], job_id)

    db = SessionLocal()
    canonical = db.query(ScrapeJobHistory).filter(ScrapeJobHistory.id == canonical_id).one()
    canonical.processed_students = 3
    canonical.passed_count = 2
    canonical.failed_count = 1
    db.commit()
    db.close()

    owner_response = client.get(
        "/api/scrape/history",
        params={"limit": 1},
        headers=users["a_headers"],
    )
    other_response = client.get(
        "/api/scrape/history",
        params={"limit": 1},
        headers=users["b_headers"],
    )

    assert owner_response.status_code == 200
    owner_data = owner_response.json()
    assert owner_data["total_count"] == 1
    assert len(owner_data["history"]) == 1
    assert owner_data["history"][0]["id"] == canonical_id
    assert owner_data["summary"] == {
        "total_jobs": 1,
        "total_students_scraped": 3,
        "avg_pass_rate": 66.7,
        "total_excel_files": 0,
    }

    assert other_response.status_code == 200
    other_data = other_response.json()
    assert other_data["total_count"] == 1
    assert len(other_data["history"]) == 1
    assert other_data["history"][0]["job_id"] == job_id

    delete_response = client.delete(
        f"/api/scrape/history/{canonical_id}",
        headers=users["a_headers"],
    )
    assert delete_response.status_code == 200

    db = SessionLocal()
    assert db.query(ScrapeJobHistory).filter(
        ScrapeJobHistory.user_id == users["a_id"],
        ScrapeJobHistory.job_id == job_id,
    ).count() == 0
    assert db.query(ScrapeJobHistory).filter(
        ScrapeJobHistory.user_id == users["b_id"],
        ScrapeJobHistory.job_id == job_id,
    ).count() == 1
    db.close()

    add_history(users["a_id"], job_id)
    add_history(users["a_id"], job_id)
    runner = server.ScrapeJobRunner(
        prefix="TEST", start=1, end=3, pad=2, sem=None, program="B.Tech.",
        user_id=users["a_id"], job_id=job_id,
    )
    runner.processed = 3
    runner.pass_count = 2
    runner.fail_count = 1
    runner._persist_history()

    db = SessionLocal()
    owner_rows = db.query(ScrapeJobHistory).filter(
        ScrapeJobHistory.user_id == users["a_id"],
        ScrapeJobHistory.job_id == job_id,
    ).all()
    db.close()
    assert len(owner_rows) == 1


def test_foreign_user_cannot_cancel_or_clear_owner_history(users):
    job_id = f"JOB-{uuid.uuid4().hex}"
    add_job(users["a_id"], job_id)
    history_a = add_history(users["a_id"], job_id)
    history_b = add_history(users["b_id"], f"JOB-{uuid.uuid4().hex}")
    runner = server.ScrapeJobRunner(
        prefix="TEST", start=1, end=1, pad=2, sem=None, program="B.Tech.",
        user_id=users["a_id"], job_id=job_id,
    )
    with server.runner_lock:
        server.scrape_runners[job_id] = runner

    cancel_response = client.post("/api/scrape/cancel", params={"job_id": job_id}, headers=users["b_headers"])
    assert cancel_response.status_code == 404
    assert runner._cancel_requested is False

    clear_response = client.delete("/api/scrape/history/clear", headers=users["b_headers"])
    assert clear_response.status_code == 200
    db = SessionLocal()
    assert db.query(ScrapeJobHistory).filter(ScrapeJobHistory.id == history_a).first() is not None
    assert db.query(ScrapeJobHistory).filter(ScrapeJobHistory.id == history_b).first() is None
    db.close()


def test_two_users_can_start_independent_jobs(users, monkeypatch):
    def mark_started(runner):
        runner.status = "running"
        runner._persist_status()

    monkeypatch.setattr(server.ScrapeJobRunner, "start_job", mark_started)
    request = {"prefix": "TEST", "start": 1, "end": 1}
    response_a = client.post("/api/scrape/start", json=request, headers=users["a_headers"])
    response_b = client.post("/api/scrape/start", json=request, headers=users["b_headers"])
    assert response_a.status_code == 200
    assert response_b.status_code == 200
    job_a = response_a.json()["job"]["job_id"]
    job_b = response_b.json()["job"]["job_id"]
    assert job_a != job_b

    db = SessionLocal()
    row_a = db.query(ScrapeJob).filter(ScrapeJob.job_id == job_a).first()
    row_b = db.query(ScrapeJob).filter(ScrapeJob.job_id == job_b).first()
    assert row_a.user_id == users["a_id"]
    assert row_b.user_id == users["b_id"]
    assert row_a.status == "running"
    assert row_b.status == "running"
    db.close()


def test_scrape_queue_caps_browsers_and_starts_queued_users_fairly(users, monkeypatch):
    monkeypatch.setattr(server, "MAX_CONCURRENT_SCRAPE_JOBS", 2)
    monkeypatch.setattr(server, "MAX_CONCURRENT_SCRAPE_JOBS_PER_USER", 1)
    started = []

    def mark_started(runner):
        runner.status = "running"
        started.append(runner.job_id)

    monkeypatch.setattr(server.ScrapeJobRunner, "start_job", mark_started)
    options = dict(prefix="TEST", start=1, end=1, pad=2, sem=None, program="B.Tech.")
    first_a, first_a_status = server.start_user_scrape_job(users["a_id"], **options)
    second_a, second_a_status = server.start_user_scrape_job(users["a_id"], **options)
    first_b, first_b_status = server.start_user_scrape_job(users["b_id"], **options)

    assert first_a_status["status"] == "running"
    assert second_a_status["status"] == "queued"
    assert first_b_status["status"] == "running"
    assert started == [first_a.job_id, first_b.job_id]

    with server.runner_lock:
        first_a.status = "completed"
        server.scrape_runners.pop(first_a.job_id)
        server._schedule_queued_jobs_locked()

    assert second_a.status == "running"
    assert first_b.status == "running"
    assert started == [first_a.job_id, first_b.job_id, second_a.job_id]


def test_queued_job_cancel_only_releases_its_own_queue_slot(users, monkeypatch):
    monkeypatch.setattr(server, "MAX_CONCURRENT_SCRAPE_JOBS", 1)
    monkeypatch.setattr(server, "MAX_CONCURRENT_SCRAPE_JOBS_PER_USER", 1)
    monkeypatch.setattr(server.ScrapeJobRunner, "start_job", lambda runner: setattr(runner, "status", "running"))
    options = dict(prefix="TEST", start=1, end=1, pad=2, sem=None, program="B.Tech.")

    active, _ = server.start_user_scrape_job(users["a_id"], **options)
    queued, queued_status = server.start_user_scrape_job(users["b_id"], **options)
    assert queued_status["status"] == "queued"

    cancelled = server.cancel_user_scrape_job(users["b_id"], queued.job_id)

    assert cancelled is queued
    assert queued.status == "cancelled"
    assert active.status == "running"
    with server.runner_lock:
        assert queued.job_id not in server.scrape_runners
        assert server.scrape_runners[active.job_id] is active


def test_scrape_queue_rejects_submissions_after_configured_pending_limit(users, monkeypatch):
    monkeypatch.setattr(server, "MAX_CONCURRENT_SCRAPE_JOBS", 1)
    monkeypatch.setattr(server, "MAX_CONCURRENT_SCRAPE_JOBS_PER_USER", 1)
    monkeypatch.setattr(server, "MAX_QUEUED_SCRAPE_JOBS_PER_USER", 1)
    monkeypatch.setattr(server.ScrapeJobRunner, "start_job", lambda runner: setattr(runner, "status", "running"))
    options = dict(prefix="TEST", start=1, end=1, pad=2, sem=None, program="B.Tech.")

    server.start_user_scrape_job(users["a_id"], **options)
    server.start_user_scrape_job(users["a_id"], **options)

    with pytest.raises(HTTPException) as error:
        server.start_user_scrape_job(users["a_id"], **options)
    assert error.value.status_code == 429


def test_concurrent_delayed_jobs_keep_logs_and_failure_states_independent(users, monkeypatch):
    rendezvous = threading.Barrier(2)
    thread_lock = threading.Lock()
    threads = []

    def delayed_start(runner):
        runner.status = "running"
        runner._persist_status()

        def execute():
            context_token = server._current_job_runner.set(runner)
            try:
                rendezvous.wait(timeout=5)
                time.sleep(0.05)
                runner._emit_log(f"private-user-{runner.user_id}")
                runner.records.append({"enrollment": f"USER{runner.user_id}"})
                runner.status = "failed" if runner.user_id == users["a_id"] else "completed"
                runner.notify_progress()
                runner._persist_history()
            finally:
                with server.runner_lock:
                    server.scrape_runners.pop(runner.job_id, None)
                    server._schedule_queued_jobs_locked()
                server._current_job_runner.reset(context_token)

        thread = threading.Thread(target=execute)
        with thread_lock:
            threads.append(thread)
        thread.start()

    monkeypatch.setattr(server.ScrapeJobRunner, "start_job", delayed_start)
    options = dict(prefix="TEST", start=1, end=1, pad=2, sem=None, program="B.Tech.")
    runner_a, _ = server.start_user_scrape_job(users["a_id"], **options)
    runner_b, _ = server.start_user_scrape_job(users["b_id"], **options)

    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()

    assert runner_a.status == "failed"
    assert runner_a.records == [{"enrollment": f"USER{users['a_id']}"}]
    assert runner_b.status == "completed"
    assert runner_b.records == [{"enrollment": f"USER{users['b_id']}"}]
    events = []
    while not server.update_queue.empty():
        event = server.update_queue.get_nowait()
        if event.get("job_id") in {runner_a.job_id, runner_b.job_id}:
            events.append(event)
    assert all(
        event["user_id"] == (users["a_id"] if event["job_id"] == runner_a.job_id else users["b_id"])
        for event in events
    )
    assert any(event.get("message") == f"private-user-{users['a_id']}" for event in events)
    assert any(event.get("message") == f"private-user-{users['b_id']}" for event in events)


def test_interrupted_jobs_are_marked_failed_without_losing_saved_results(users):
    job_id = f"JOB-{uuid.uuid4().hex}"
    saved_records = [{"enrollment": "TEST01", "result": "PASS"}]
    add_job(
        users["a_id"],
        job_id,
        "running",
        {"status": "running", "job_id": job_id, "records": saved_records, "processed": 1},
    )

    server.mark_interrupted_scrape_jobs_failed()

    db = SessionLocal()
    job = db.query(ScrapeJob).filter(ScrapeJob.job_id == job_id).one()
    history = db.query(ScrapeJobHistory).filter(ScrapeJobHistory.job_id == job_id).one()
    db.close()
    assert job.status == "failed"
    assert json.loads(job.status_json)["records"] == saved_records
    assert history.user_id == users["a_id"]
    assert history.status == "failed"


def test_websocket_events_are_targeted_to_owner_and_job(users):
    class FakeSocket:
        def __init__(self):
            self.messages = []

        async def send_json(self, message):
            self.messages.append(message)

    async def verify_routing():
        manager = server.ConnectionManager()
        owner_socket = FakeSocket()
        other_user_socket = FakeSocket()
        other_job_socket = FakeSocket()
        manager.active_connections = {
            owner_socket: (users["a_id"], "job-a"),
            other_user_socket: (users["b_id"], "job-b"),
            other_job_socket: (users["a_id"], "job-c"),
        }
        await manager.send_to_owner(users["a_id"], "job-a", {"type": "status", "job_id": "job-a"})
        assert len(owner_socket.messages) == 1
        assert other_user_socket.messages == []
        assert other_job_socket.messages == []
        await manager.send_to_owner(users["b_id"], "job-b", {"type": "status", "job_id": "job-b"})
        assert len(other_user_socket.messages) == 1
        assert len(owner_socket.messages) == 1
        assert other_job_socket.messages == []

    asyncio.run(verify_routing())


def test_websocket_rejects_subscription_to_another_users_job(users):
    job_id = f"JOB-{uuid.uuid4().hex}"
    add_job(users["a_id"], job_id)
    token = users["b_headers"]["Authorization"].split(" ", 1)[1]

    with pytest.raises(WebSocketDisconnect) as disconnected:
        with client.websocket_connect(
            f"/api/ws?job_id={job_id}",
            subprotocols=["resultai", token],
        ):
            pass

    assert disconnected.value.code == 4404


def test_scrape_endpoints_require_authentication():
    assert client.get("/api/scrape/status").status_code == 401
    assert client.get("/api/scrape/history").status_code == 401
    assert client.post("/api/scrape/start", json={"prefix": "TEST", "start": 1, "end": 1}).status_code == 401

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/api/ws"):
            pass
