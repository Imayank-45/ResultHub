from sqlalchemy import Column, create_engine, inspect, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateColumn

from backend.db.migrations import _LEGACY_COLUMNS, migrate_legacy_columns


def test_migrate_legacy_columns_adds_postgres_compatible_schema_idempotently(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.sqlite'}")
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))
            connection.execute(
                text("CREATE TABLE mid_sem_student_marks (id INTEGER PRIMARY KEY)")
            )
            connection.execute(
                text(
                    "CREATE TABLE mid_sem_subjects "
                    "(id INTEGER PRIMARY KEY, branch VARCHAR(50), subject_code VARCHAR(50))"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO mid_sem_subjects (id, branch, subject_code) "
                    "VALUES (1, 'CS', 'CS101')"
                )
            )

        migrate_legacy_columns(engine)
        migrate_legacy_columns(engine)

        columns = {
            table: {column["name"] for column in inspect(engine).get_columns(table)}
            for table in ("users", "mid_sem_student_marks", "mid_sem_subjects")
        }
        assert "email_verified" in columns["users"]
        assert "absence_type" in columns["mid_sem_student_marks"]
        assert {"mst_enabled", "is_elective", "updated_at"} <= columns[
            "mid_sem_subjects"
        ]

        with engine.connect() as connection:
            migrated = connection.execute(
                text(
                    "SELECT mst_enabled, is_elective, updated_at "
                    "FROM mid_sem_subjects WHERE id = 1"
                )
            ).one()
        assert migrated.mst_enabled in (True, 1)
        assert migrated.is_elective in (False, 0)
        assert migrated.updated_at is not None
    finally:
        engine.dispose()


def test_legacy_columns_compile_to_postgresql_ddl():
    for column_specs in _LEGACY_COLUMNS.values():
        for name, column_type, nullable, server_default in column_specs:
            column = Column(
                name,
                column_type,
                nullable=nullable,
                server_default=server_default,
            )
            ddl = str(CreateColumn(column).compile(dialect=postgresql.dialect()))
            assert "DATETIME" not in ddl
            assert "DEFAULT 1" not in ddl
            assert "DEFAULT 0" not in ddl
