"""Alembic graph and transactional round-trip evidence."""

from __future__ import annotations

import os

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.engine import Engine
from tests.postgres_safety import truncate_allowed

GS_I2_TABLES = {
    "delivery_inbox",
    "work_record",
    "work_attempt",
    "canonical_observation",
    "current_observation_pointer",
    "analysis_view",
    "analysis_view_observation",
    "audit_event",
}
GS_I4_TABLES = {
    "preparedness_profile",
    "preparedness_assessment",
    "preparedness_assessment_evidence",
}
GS_I5_TABLES = {
    "installation_observation",
    "repository_authorization",
}
GS_I6_TABLES = {"security_event"}
GS_I7_TABLES = {"scheduled_refresh"}
GS_I8_TABLES = {
    "oauth_login_transaction",
    "operator_authorization",
    "operator_session",
    "operator_audit_event",
}
EXPECTED_TABLES = (
    GS_I2_TABLES
    | GS_I4_TABLES
    | GS_I5_TABLES
    | GS_I6_TABLES
    | GS_I7_TABLES
    | GS_I8_TABLES
)
GS_I2_APPEND_ONLY_TABLES = {
    "delivery_inbox",
    "canonical_observation",
    "analysis_view",
    "analysis_view_observation",
    "audit_event",
}
GS_I5_APPEND_ONLY_TABLES = {"installation_observation"}
GS_I6_APPEND_ONLY_TABLES = {"security_event"}
EXPECTED_APPEND_ONLY_TABLES = (
    GS_I2_APPEND_ONLY_TABLES
    | GS_I4_TABLES
    | GS_I5_APPEND_ONLY_TABLES
    | GS_I6_APPEND_ONLY_TABLES
    | {"operator_audit_event"}
)


def _config() -> Config:
    return Config("alembic.ini")


def _application_tables(engine: Engine) -> set[str]:
    with engine.connect() as connection:
        return set(
            connection.execute(
                sa.text(
                    "SELECT tablename FROM pg_catalog.pg_tables "
                    "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
                )
            ).scalars()
        )


def _append_only_trigger_tables(engine: Engine) -> set[str]:
    with engine.connect() as connection:
        return set(
            connection.execute(
                sa.text(
                    "SELECT c.relname FROM pg_trigger t "
                    "JOIN pg_class c ON c.oid = t.tgrelid "
                    "JOIN pg_proc p ON p.oid = t.tgfoid "
                    "WHERE NOT t.tgisinternal "
                    "AND c.relnamespace = 'public'::regnamespace "
                    "AND p.proname = 'gs_i1_reject_append_only_mutation'"
                )
            ).scalars()
        )


def _truncate_application_data(engine: Engine) -> None:
    with engine.begin() as connection, truncate_allowed(connection):
        connection.exec_driver_sql(
            "TRUNCATE TABLE " + ", ".join(sorted(EXPECTED_TABLES)) + " CASCADE"
        )


def test_exactly_nine_linear_revisions_and_one_head() -> None:
    script = ScriptDirectory.from_config(_config())
    revisions = list(script.walk_revisions())
    assert [(item.revision, item.down_revision) for item in revisions] == [
        ("gs_r1_0009", "gs_r1_0008"),
        ("gs_r1_0008", "gs_i8_0007"),
        ("gs_i8_0007", "gs_i7_0006"),
        ("gs_i7_0006", "gs_i6_0005"),
        ("gs_i6_0005", "gs_i5_0004"),
        ("gs_i5_0004", "gs_i4_0003"),
        ("gs_i4_0003", "gs_i2_0002"),
        ("gs_i2_0002", "gs_i1_0001"),
        ("gs_i1_0001", None),
    ]
    assert script.get_heads() == ["gs_r1_0009"]


def test_gs_i8_upgrade_downgrade_and_reupgrade(postgres_engine: Engine) -> None:
    command.downgrade(_config(), "gs_i7_0006")
    assert _application_tables(postgres_engine) == EXPECTED_TABLES - GS_I8_TABLES
    command.upgrade(_config(), "gs_i8_0007")
    assert _application_tables(postgres_engine) == EXPECTED_TABLES
    assert _append_only_trigger_tables(postgres_engine) == EXPECTED_APPEND_ONLY_TABLES
    command.downgrade(_config(), "gs_i7_0006")
    assert _application_tables(postgres_engine) == EXPECTED_TABLES - GS_I8_TABLES
    command.upgrade(_config(), "head")
    assert _application_tables(postgres_engine) == EXPECTED_TABLES
    assert _append_only_trigger_tables(postgres_engine) == EXPECTED_APPEND_ONLY_TABLES


def test_audit_history_cannot_be_truncated_and_guard_is_reversible(
    postgres_engine: Engine,
) -> None:
    def truncate() -> None:
        with postgres_engine.connect() as connection:
            transaction = connection.begin()
            try:
                connection.exec_driver_sql("TRUNCATE operator_audit_event")
            finally:
                transaction.rollback()

    with pytest.raises(sa.exc.DBAPIError, match="TRUNCATE is prohibited"):
        truncate()
    command.downgrade(_config(), "gs_i8_0007")
    assert _application_tables(postgres_engine) == EXPECTED_TABLES
    truncate()
    command.upgrade(_config(), "head")
    with pytest.raises(sa.exc.DBAPIError, match="TRUNCATE is prohibited"):
        truncate()


@pytest.mark.parametrize("table", sorted(EXPECTED_APPEND_ONLY_TABLES))
def test_saved_history_cannot_be_emptied(postgres_engine: Engine, table: str) -> None:
    with (
        postgres_engine.connect() as connection,
        pytest.raises(sa.exc.DBAPIError, match="TRUNCATE is prohibited"),
    ):
        connection.exec_driver_sql(f"TRUNCATE {table} CASCADE")


def test_the_guards_of_the_saved_history_are_reversible(
    postgres_engine: Engine,
) -> None:
    def guards() -> int:
        with postgres_engine.connect() as connection:
            query = "SELECT count(*) FROM pg_trigger WHERE tgname LIKE '%_truncate'"
            return int(connection.scalar(sa.text(query)) or 0)

    assert guards() == len(EXPECTED_APPEND_ONLY_TABLES)
    command.downgrade(_config(), "gs_r1_0008")
    assert guards() == 1
    command.upgrade(_config(), "head")
    assert guards() == len(EXPECTED_APPEND_ONLY_TABLES)


def test_transactional_downgrade_and_reupgrade(
    postgres_database_url: str,
    postgres_engine: Engine,
) -> None:
    assert os.environ["GS_TEST_DATABASE_URL"] == postgres_database_url
    assert _application_tables(postgres_engine) == EXPECTED_TABLES
    assert _append_only_trigger_tables(postgres_engine) == EXPECTED_APPEND_ONLY_TABLES
    _truncate_application_data(postgres_engine)
    command.downgrade(_config(), "gs_i5_0004")
    assert _application_tables(postgres_engine) == (
        GS_I2_TABLES | GS_I4_TABLES | GS_I5_TABLES
    )
    assert _append_only_trigger_tables(postgres_engine) == (
        GS_I2_APPEND_ONLY_TABLES | GS_I4_TABLES | GS_I5_APPEND_ONLY_TABLES
    )
    inspector = sa.inspect(postgres_engine)
    assert "raw_payload_digest" not in {
        column["name"] for column in inspector.get_columns("delivery_inbox")
    }
    command.upgrade(_config(), "head")
    assert _application_tables(postgres_engine) == EXPECTED_TABLES
    assert _append_only_trigger_tables(postgres_engine) == EXPECTED_APPEND_ONLY_TABLES

    _truncate_application_data(postgres_engine)
    command.downgrade(_config(), "gs_i4_0003")
    assert _application_tables(postgres_engine) == GS_I2_TABLES | GS_I4_TABLES
    assert _append_only_trigger_tables(postgres_engine) == (
        GS_I2_APPEND_ONLY_TABLES | GS_I4_TABLES
    )
    command.upgrade(_config(), "head")
    assert _application_tables(postgres_engine) == EXPECTED_TABLES
    assert _append_only_trigger_tables(postgres_engine) == EXPECTED_APPEND_ONLY_TABLES


def test_nonempty_inbox_migration_fails_closed_and_can_recover(
    postgres_engine: Engine,
) -> None:
    command.downgrade(_config(), "gs_i1_0001")
    with postgres_engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO delivery_inbox "
                "(delivery_id, provider, provider_delivery_id, payload_digest, "
                "received_at) VALUES "
                "('00000000-0000-0000-0000-000000000001', 'synthetic', "
                "'historical', :digest, CURRENT_TIMESTAMP)"
            ),
            {"digest": "a" * 64},
        )
    try:
        with pytest.raises(Exception, match="refuses to identify payloads"):
            command.upgrade(_config(), "head")
        with postgres_engine.begin() as connection:
            connection.execute(sa.text("DELETE FROM delivery_inbox"))
        command.upgrade(_config(), "head")
    finally:
        with postgres_engine.connect() as connection:
            revision = connection.scalar(
                sa.text("SELECT version_num FROM alembic_version")
            )
        if revision != "gs_r1_0009":
            command.upgrade(_config(), "head")


def test_offline_sql_generation_contains_all_revisions(
    postgres_database_url: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert postgres_database_url
    command.upgrade(_config(), "head", sql=True)
    output = capsys.readouterr().out
    assert "Running upgrade  -> gs_i1_0001" in output
    assert "Running upgrade gs_i1_0001 -> gs_i2_0002" in output
    assert "Running upgrade gs_i2_0002 -> gs_i4_0003" in output
    assert "Running upgrade gs_i4_0003 -> gs_i5_0004" in output
    assert "Running upgrade gs_i5_0004 -> gs_i6_0005" in output
    assert "Running upgrade gs_i6_0005 -> gs_i7_0006" in output
    assert "Running upgrade gs_i7_0006 -> gs_i8_0007" in output
    assert "Running upgrade gs_i8_0007 -> gs_r1_0008" in output
    assert "Running upgrade gs_r1_0008 -> gs_r1_0009" in output


def test_gs_i7_upgrade_downgrade_reupgrade_preserves_historical_delivery_work(
    postgres_engine: Engine,
) -> None:
    _truncate_application_data(postgres_engine)
    command.downgrade(_config(), "gs_i6_0005")
    delivery_id = "10000000-0000-4000-8000-000000000001"
    work_id = "20000000-0000-4000-8000-000000000001"
    with postgres_engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO delivery_inbox "
                "(delivery_id, provider, provider_delivery_id, payload_digest, "
                "raw_payload_digest, received_at, payload_schema_id, "
                "payload_schema_version, canonical_payload, payload_digest_format) "
                "VALUES (:delivery_id, 'github', :provider_delivery_id, :digest, "
                ":raw_digest, CURRENT_TIMESTAMP, "
                "'github-steward.github-webhook-delivery/v1', 1, "
                "CAST(:payload AS jsonb), 'jcs-sha256/v1')"
            ),
            {
                "delivery_id": delivery_id,
                "provider_delivery_id": "30000000-0000-4000-8000-000000000001",
                "digest": "a" * 64,
                "raw_digest": "b" * 64,
                "payload": ('{"entity_kind":"github_repository","entity_id":"770001"}'),
            },
        )
        connection.execute(
            sa.text(
                "INSERT INTO work_record "
                "(work_record_id, delivery_id, work_type, state, available_at) "
                "VALUES (:work_id, :delivery_id, 'REFRESH_GITHUB_REPOSITORY', "
                "'AVAILABLE', CURRENT_TIMESTAMP)"
            ),
            {"work_id": work_id, "delivery_id": delivery_id},
        )
    command.upgrade(_config(), "head")
    with postgres_engine.connect() as connection:
        row = connection.execute(
            sa.text(
                "SELECT delivery_id, scheduled_refresh_id, refresh_generation "
                "FROM work_record WHERE work_record_id = :work_id"
            ),
            {"work_id": work_id},
        ).one()
    assert str(row.delivery_id) == delivery_id
    assert row.scheduled_refresh_id is None
    assert row.refresh_generation is None
    command.downgrade(_config(), "gs_i6_0005")
    with postgres_engine.connect() as connection:
        assert (
            connection.scalar(
                sa.text(
                    "SELECT count(*) FROM work_record WHERE work_record_id = :work_id"
                ),
                {"work_id": work_id},
            )
            == 1
        )
    with postgres_engine.begin() as connection:
        connection.exec_driver_sql("TRUNCATE delivery_inbox CASCADE")
    command.upgrade(_config(), "head")
