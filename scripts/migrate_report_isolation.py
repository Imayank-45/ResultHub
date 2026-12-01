"""Create the additive tables and indexes for owner-scoped report storage."""

import backend.utils.env_loader

from backend.db.database import engine
from backend.db.models import ReportJob, ReportUpload


def migrate() -> None:
    ReportUpload.__table__.create(bind=engine, checkfirst=True)
    ReportJob.__table__.create(bind=engine, checkfirst=True)


if __name__ == "__main__":
    migrate()
    print("Owner-scoped report tables are up to date.")
