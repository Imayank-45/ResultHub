from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    MetaData,
    String,
    Table,
    func,
    inspect,
    text,
    update,
)
from sqlalchemy.engine import Engine
from sqlalchemy.schema import CreateColumn


_LEGACY_COLUMNS = {
    "users": (
        ("email_verified", Boolean, False, text("TRUE")),
    ),
    "mid_sem_student_marks": (
        ("absence_type", String(30), True, None),
    ),
    "mid_sem_subjects": (
        ("mst_enabled", Boolean, False, text("TRUE")),
        ("is_elective", Boolean, False, text("FALSE")),
        ("updated_at", DateTime, False, text("CURRENT_TIMESTAMP")),
    ),
}


def migrate_legacy_columns(engine: Engine) -> None:
    """Add columns introduced after the initial schema using dialect-aware DDL."""
    with engine.begin() as connection:
        inspector = inspect(connection)
        tables = set(inspector.get_table_names())

        for table_name, columns in _LEGACY_COLUMNS.items():
            if table_name not in tables:
                continue

            existing_columns = {
                column["name"] for column in inspector.get_columns(table_name)
            }
            table = Table(table_name, MetaData(), autoload_with=connection)

            for name, column_type, nullable, server_default in columns:
                if name in existing_columns:
                    continue

                if engine.dialect.name == "sqlite" and name == "updated_at":
                    nullable = True
                    server_default = None

                migration_column = Column(
                    name,
                    column_type,
                    nullable=nullable,
                    server_default=server_default,
                )
                quoted_table_name = connection.dialect.identifier_preparer.quote(
                    table_name
                )
                column_ddl = CreateColumn(migration_column).compile(
                    dialect=connection.dialect
                )
                connection.exec_driver_sql(
                    f"ALTER TABLE {quoted_table_name} ADD COLUMN {column_ddl}"
                )
                existing_columns.add(name)

                if name == "updated_at":
                    updated_table = Table(
                        table_name, MetaData(), autoload_with=connection
                    )
                    connection.execute(
                        update(updated_table)
                        .where(updated_table.c.updated_at.is_(None))
                        .values(updated_at=func.current_timestamp())
                    )
