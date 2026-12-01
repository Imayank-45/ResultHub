"""
api.py
------
FastAPI router for the AI Report Generator.

Provides endpoints for report generation and download.
This router can be optionally mounted by the main backend server:

    from report_generator.api import report_router
    app.include_router(report_router, prefix="/api/report")

NOTE: This does NOT modify the existing server.py.
"""

from __future__ import annotations

import os
import threading
import uuid
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Depends
from fastapi.responses import FileResponse
from pydantic import BaseModel

from report_generator.generate_report import generate_report
from backend.db.auth import get_current_user
from backend.db.database import BASE_DIR, SessionLocal
from backend.db.models import ReportJob, ReportUpload, ScrapeJob, ScrapeJobHistory, User


# ═══════════════════════════════════════════════════════════════════════
#  ROUTER
# ═══════════════════════════════════════════════════════════════════════

report_router = APIRouter(tags=["Report Generator"])


class ReportRequest(BaseModel):
    """Request schema for report generation."""
    upload_id: Optional[str] = None
    scrape_job_id: Optional[str] = None
    excel_path: Optional[str] = None
    compare_upload_id: Optional[str] = None
    compare_scrape_job_id: Optional[str] = None
    compare_path: Optional[str] = None
    college_name: str = "Rajiv Gandhi Proudyogiki Vishwavidyalaya"
    department: str = "Department of Information Technology"
    semester: str = ""
    program: str = "B.Tech."
    job_id: str = ""
    max_student_pages: Optional[int] = 100
    report_type: Optional[str] = "quick"


class ReportResponse(BaseModel):
    """Response schema for report generation."""
    status: str
    report_id: str
    source_filename: str
    message: str


_report_generation_lock = threading.Lock()


def _user_data_dir(user_id: int) -> str:
    return os.path.realpath(os.path.join(BASE_DIR, "data", "users", str(user_id)))


def _user_report_dir(user_id: int) -> str:
    return os.path.join(_user_data_dir(user_id), "reports")


def _safe_owned_file(root: str, stored_path: str) -> str:
    root = os.path.realpath(root)
    path = os.path.realpath(stored_path)
    try:
        if os.path.commonpath([root, path]) != root:
            raise HTTPException(status_code=404, detail="Report file not found.")
    except ValueError:
        raise HTTPException(status_code=404, detail="Report file not found.")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Report file not found.")
    return path


def _resolve_owned_source(
    db,
    user_id: int,
    *,
    upload_id: Optional[str] = None,
    scrape_job_id: Optional[str] = None,
    legacy_path: Optional[str] = None,
) -> tuple[str, str, Optional[str], Optional[str]]:
    """Return an input path only when an owner-scoped DB row authorizes it."""
    supplied_sources = sum(bool(source) for source in (upload_id, scrape_job_id, legacy_path))
    if supplied_sources != 1:
        raise HTTPException(status_code=400, detail="Provide exactly one owned report input.")

    if upload_id:
        upload = db.query(ReportUpload).filter(
            ReportUpload.upload_id == upload_id,
            ReportUpload.user_id == user_id,
        ).first()
        if not upload:
            raise HTTPException(status_code=404, detail="Report upload not found.")
        path = _safe_owned_file(os.path.join(_user_report_dir(user_id), "uploads"), upload.stored_path)
        return path, upload.original_filename, upload.upload_id, None

    if scrape_job_id:
        job = db.query(ScrapeJob).filter(
            ScrapeJob.job_id == scrape_job_id,
            ScrapeJob.user_id == user_id,
        ).first()
        stored_path = job.excel_file_path if job else None
        if not stored_path:
            history = db.query(ScrapeJobHistory).filter(
                ScrapeJobHistory.job_id == scrape_job_id,
                ScrapeJobHistory.user_id == user_id,
            ).first()
            stored_path = history.excel_file_path if history else None
        if not stored_path:
            raise HTTPException(status_code=404, detail="Scrape output not found.")
        path = _safe_owned_file(_user_data_dir(user_id), stored_path)
        return path, os.path.basename(path), None, scrape_job_id

    if legacy_path:
        candidate = os.path.realpath(
            legacy_path if os.path.isabs(legacy_path) else os.path.join(BASE_DIR, legacy_path)
        )
        upload = db.query(ReportUpload).filter(ReportUpload.user_id == user_id).all()
        for item in upload:
            if os.path.realpath(item.stored_path) == candidate:
                path = _safe_owned_file(os.path.join(_user_report_dir(user_id), "uploads"), item.stored_path)
                return path, item.original_filename, item.upload_id, None

        jobs = db.query(ScrapeJob).filter(
            ScrapeJob.user_id == user_id,
            ScrapeJob.excel_file_path.isnot(None),
        ).all()
        histories = db.query(ScrapeJobHistory).filter(
            ScrapeJobHistory.user_id == user_id,
            ScrapeJobHistory.excel_file_path.isnot(None),
        ).all()
        for job in jobs:
            if os.path.realpath(job.excel_file_path) == candidate:
                return _safe_owned_file(_user_data_dir(user_id), job.excel_file_path), os.path.basename(candidate), None, job.job_id
        for history in histories:
            if os.path.realpath(history.excel_file_path) == candidate:
                return _safe_owned_file(_user_data_dir(user_id), history.excel_file_path), os.path.basename(candidate), None, history.job_id

    raise HTTPException(status_code=404, detail="Owned report input not found.")


def _report_payload(report: ReportJob) -> dict:
    return {
        "report_id": report.report_id,
        "status": report.status,
        "report_type": report.report_type,
        "source_filename": report.source_filename,
        "created_at": report.created_at.isoformat(),
        "updated_at": report.updated_at.isoformat(),
        "error": report.error_message,
    }


@report_router.post("/upload")
async def upload_excel_file(request: Request, filename: str, current_user: User = Depends(get_current_user)):
    """Save an upload under a random, owner-specific path and persist its ownership."""
    safe_name = os.path.basename(filename.replace("\\", "/"))[:255] or "upload.xlsx"
    extension = os.path.splitext(safe_name)[1].lower()
    if extension not in {".xlsx", ".xls", ".csv"}:
        raise HTTPException(status_code=400, detail="Unsupported report input format.")

    upload_dir = os.path.join(_user_report_dir(current_user.id), "uploads")
    os.makedirs(upload_dir, exist_ok=True)
    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="Uploaded report file is empty.")

    upload_id = uuid.uuid4().hex
    file_path = os.path.join(upload_dir, f"{upload_id}{extension}")
    with open(file_path, "xb") as output_file:
        output_file.write(body)

    db = SessionLocal()
    try:
        db.add(ReportUpload(
            upload_id=upload_id,
            user_id=current_user.id,
            original_filename=safe_name,
            stored_path=os.path.realpath(file_path),
            file_size_bytes=len(body),
        ))
        db.commit()
    except Exception:
        db.rollback()
        try:
            os.remove(file_path)
        except OSError:
            pass
        raise HTTPException(status_code=500, detail="Could not save report upload.")
    finally:
        db.close()

    return {"upload_id": upload_id, "original_filename": safe_name, "file_size_bytes": len(body)}


@report_router.post("/generate", response_model=ReportResponse)
def generate_report_endpoint(req: ReportRequest, current_user: User = Depends(get_current_user)):
    """Generate a report using an owner-verified upload or scrape output."""
    report_id = uuid.uuid4().hex
    db = SessionLocal()
    report_directory = os.path.join(_user_report_dir(current_user.id), "jobs", report_id)
    report_created = False
    try:
        input_path, source_filename, upload_id, source_job_id = _resolve_owned_source(
            db,
            current_user.id,
            upload_id=req.upload_id,
            scrape_job_id=req.scrape_job_id,
            legacy_path=req.excel_path,
        )
        compare_path = None
        compare_upload_id = None
        compare_job_id = None
        if req.compare_upload_id or req.compare_scrape_job_id or req.compare_path:
            compare_path, _, compare_upload_id, compare_job_id = _resolve_owned_source(
                db,
                current_user.id,
                upload_id=req.compare_upload_id,
                scrape_job_id=req.compare_scrape_job_id,
                legacy_path=req.compare_path,
            )

        output_directory = os.path.join(report_directory, "output")
        os.makedirs(output_directory, exist_ok=False)
        report = ReportJob(
            report_id=report_id,
            user_id=current_user.id,
            upload_id=upload_id,
            compare_upload_id=compare_upload_id,
            source_scrape_job_id=source_job_id,
            compare_scrape_job_id=compare_job_id,
            source_filename=source_filename,
            status="generating",
            report_type=req.report_type or "quick",
        )
        db.add(report)
        db.commit()
        report_created = True
    except Exception as exc:
        db.rollback()
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(status_code=500, detail="Could not create report job.")
    finally:
        db.close()

    try:
        # Matplotlib has process-global style state; serialize rendering while each
        # job still keeps independent status, chart temp files, and output paths.
        with _report_generation_lock:
            output_path = generate_report(
                input_path=input_path,
                compare_path=compare_path,
                college_name=req.college_name,
                department=req.department,
                semester=req.semester,
                program=req.program,
                output_dir=output_directory,
                job_id=report_id,
                max_student_pages=req.max_student_pages,
                report_type=req.report_type or "quick",
            )

        update_db = SessionLocal()
        try:
            report = update_db.query(ReportJob).filter(
                ReportJob.report_id == report_id,
                ReportJob.user_id == current_user.id,
            ).first()
            if report:
                report.status = "completed"
                report.output_path = os.path.realpath(output_path)
                report.error_message = None
                report.updated_at = datetime.utcnow()
                update_db.commit()
        finally:
            update_db.close()

        return ReportResponse(status="completed", report_id=report_id, source_filename=source_filename, message="Report generated successfully.")
    except Exception:
        if report_created:
            failed_db = SessionLocal()
            try:
                report = failed_db.query(ReportJob).filter(
                    ReportJob.report_id == report_id,
                    ReportJob.user_id == current_user.id,
                ).first()
                if report:
                    report.status = "failed"
                    report.error_message = "Report generation failed."
                    report.updated_at = datetime.utcnow()
                    failed_db.commit()
            finally:
                failed_db.close()
            # The path is derived from the verified owner and random report ID.
            owner_report_root = os.path.realpath(os.path.join(_user_report_dir(current_user.id), "jobs"))
            safe_report_directory = os.path.realpath(report_directory)
            if os.path.commonpath([owner_report_root, safe_report_directory]) == owner_report_root:
                import shutil
                shutil.rmtree(safe_report_directory, ignore_errors=True)
        raise HTTPException(status_code=500, detail="Report generation failed.")


@report_router.get("/download")
def download_report(report_id: str, current_user: User = Depends(get_current_user)):
    """Download only a report whose database owner is the authenticated user."""
    db = SessionLocal()
    try:
        report = db.query(ReportJob).filter(
            ReportJob.report_id == report_id,
            ReportJob.user_id == current_user.id,
            ReportJob.status == "completed",
        ).first()
        if not report or not report.output_path:
            raise HTTPException(status_code=404, detail="Report not found.")
        safe_path = _safe_owned_file(os.path.join(_user_report_dir(current_user.id), "jobs", report_id, "output"), report.output_path)
    finally:
        db.close()

    return FileResponse(
        path=safe_path,
        filename=os.path.basename(safe_path),
        media_type="application/pdf"
    )


@report_router.get("/status")
def get_report_status(report_id: Optional[str] = None, current_user: User = Depends(get_current_user)):
    """Get one owned report's status, or the latest status belonging to this user."""
    db = SessionLocal()
    try:
        query = db.query(ReportJob).filter(ReportJob.user_id == current_user.id)
        report = query.filter(ReportJob.report_id == report_id).first() if report_id else query.order_by(ReportJob.created_at.desc()).first()
        if not report:
            if report_id:
                raise HTTPException(status_code=404, detail="Report not found.")
            return {"status": "idle", "report_id": None, "reports": []}
        return _report_payload(report)
    finally:
        db.close()


@report_router.get("/jobs")
def list_report_jobs(limit: int = 20, current_user: User = Depends(get_current_user)):
    db = SessionLocal()
    try:
        jobs = db.query(ReportJob).filter(
            ReportJob.user_id == current_user.id
        ).order_by(ReportJob.created_at.desc()).limit(max(1, min(limit, 100))).all()
        return {"reports": [_report_payload(job) for job in jobs]}
    finally:
        db.close()
