"""Credential-safe boundaries for the disposable PostgreSQL test harness."""

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import text
from sqlalchemy.engine import URL, Connection, Engine, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError


@contextmanager
def operator_audit_truncate_allowed(connection: Connection) -> Iterator[None]:
    """Lift the audit TRUNCATE guard for harness cleanup in this transaction only."""

    statement = (
        "ALTER TABLE operator_audit_event {} TRIGGER "
        "trg_operator_audit_event_reject_truncate"
    )
    connection.exec_driver_sql(statement.format("DISABLE"))
    yield
    connection.exec_driver_sql(statement.format("ENABLE"))


@contextmanager
def truncate_allowed(connection: Connection) -> Iterator[None]:
    """Lift every TRUNCATE guard for harness cleanup in this transaction only."""

    tables = connection.execute(
        text(
            "SELECT tgrelid::regclass::text, tgname FROM pg_trigger "
            "WHERE tgname LIKE 'trg_%_reject_truncate'"
        )
    ).all()
    for table, trigger in tables:
        connection.exec_driver_sql(f"ALTER TABLE {table} DISABLE TRIGGER {trigger}")
    yield
    for table, trigger in tables:
        connection.exec_driver_sql(f"ALTER TABLE {table} ENABLE TRIGGER {trigger}")


class LocalTestDatabaseUnavailable(RuntimeError):
    """Credential-free diagnostic for local test database failures."""


def safe_database_url(raw: str) -> URL:
    failed = False
    try:
        value = make_url(raw)
    except (ArgumentError, ValueError, TypeError):
        failed = True
    finally:
        # Keep a malformed credential-bearing input out of this frame if a
        # diagnostic tool elects to render project locals.
        del raw
    if failed:
        raise LocalTestDatabaseUnavailable(
            "local test database configuration is invalid"
        )
    return value


@contextmanager
def safe_database_connection(engine: Engine) -> Iterator[Connection]:
    """Discard driver/SQLAlchemy chains that may contain connection inputs."""

    failed = False
    try:
        with engine.connect() as connection:
            yield connection
    except SQLAlchemyError:
        failed = True
    if failed:
        # Raise after leaving the handler: no credential-bearing exception is
        # retained through __context__ or __cause__ for pytest to render.
        raise LocalTestDatabaseUnavailable("local test database unavailable")
