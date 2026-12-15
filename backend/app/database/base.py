from __future__ import annotations

import logging

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


def build_engine(database_url: str) -> Engine:
    connect_args = {"check_same_thread": False, "timeout": 30} if database_url.startswith("sqlite") else {}
    engine = create_engine(database_url, connect_args=connect_args, pool_pre_ping=True)
    if database_url.startswith("sqlite"):
        from sqlalchemy import event

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_connection, _record) -> None:  # pragma: no cover - driver hook
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.close()

    return engine


def session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def create_schema(engine: Engine) -> None:
    """Create missing tables and apply additive column upgrades.

    ``create_all`` never alters an existing table, so databases created by an
    earlier release would silently lack new columns. The upgrade step adds every
    missing nullable column and the active-run uniqueness index.
    """
    from . import tables  # noqa: F401

    Base.metadata.create_all(engine)
    _add_missing_columns(engine)
    _ensure_active_run_index(engine)


def _add_missing_columns(engine: Engine) -> None:
    inspector = inspect(engine)
    with engine.begin() as connection:
        for table in Base.metadata.sorted_tables:
            if not inspector.has_table(table.name):
                continue
            existing = {column["name"] for column in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in existing:
                    continue
                if not column.nullable and column.server_default is None:
                    raise RuntimeError(
                        f"cannot add non-nullable column {table.name}.{column.name} automatically"
                    )
                column_type = column.type.compile(dialect=engine.dialect)
                logger.info("schema upgrade: adding %s.%s", table.name, column.name)
                connection.execute(
                    text(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {column_type}')
                )


def _ensure_active_run_index(engine: Engine) -> None:
    """Retire duplicate active runs left by older releases, then enforce uniqueness."""
    if engine.dialect.name not in {"sqlite", "postgresql"}:
        return
    with engine.begin() as connection:
        duplicates = connection.execute(
            text(
                "SELECT workflow_run_id, incident_id FROM workflow_runs "
                "WHERE status IN ('QUEUED','RUNNING') ORDER BY started_at DESC"
            )
        ).all()
        seen: set[str] = set()
        for run_id, incident_id in duplicates:
            if incident_id in seen:
                connection.execute(
                    text(
                        "UPDATE workflow_runs SET status='FAILED', "
                        "error='superseded duplicate active run retired during schema upgrade' "
                        "WHERE workflow_run_id=:run_id"
                    ),
                    {"run_id": run_id},
                )
            seen.add(incident_id)
        connection.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_workflow_runs_one_active_per_incident "
                "ON workflow_runs (incident_id) WHERE status IN ('QUEUED','RUNNING')"
            )
        )
