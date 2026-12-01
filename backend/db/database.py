import os
from typing import Mapping, Optional
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "result_ai.db")


def resolve_database_url(environ: Optional[Mapping[str, str]] = None) -> str:
    environment = os.environ if environ is None else environ
    database_url = environment.get("DATABASE_URL", "").strip()
    is_railway = any(
        environment.get(name)
        for name in ("RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID", "RAILWAY_SERVICE_ID")
    )

    if not database_url:
        if is_railway:
            raise RuntimeError(
                "DATABASE_URL must be configured on Railway. Attach a PostgreSQL "
                "database and set DATABASE_URL to its connection URL."
            )
        return f"sqlite:///{DB_PATH}"

    if database_url.startswith("postgres://"):
        database_url = "postgresql://" + database_url[len("postgres://"):]

    return database_url


DATABASE_URL = resolve_database_url()

# Handle SQLite specific connect args
connect_args = {}
if DATABASE_URL.startswith("sqlite"):
    connect_args = {"check_same_thread": False}

engine = create_engine(
    DATABASE_URL,
    connect_args=connect_args,
    pool_pre_ping=True
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
