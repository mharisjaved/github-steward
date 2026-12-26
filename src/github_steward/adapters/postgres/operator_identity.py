"""Operator repositories on the caller's shared root connection."""

from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection, RowMapping

from github_steward.adapters.postgres.metadata import (
    oauth_login_transaction as oauth,
)
from github_steward.adapters.postgres.metadata import (
    operator_audit_event as audit,
)
from github_steward.adapters.postgres.metadata import (
    operator_authorization as authorization,
)
from github_steward.adapters.postgres.metadata import (
    operator_session as session,
)
from github_steward.domain.operator_identity import (
    OAuthLoginTransactionV1,
    OAuthTransactionStatus,
    OperatorAuditEventV1,
    OperatorAuthorizationStatus,
    OperatorAuthorizationV1,
    OperatorCapability,
    OperatorSessionV1,
    positive_id,
)


def _utc(values: dict[str, object], *fields: str) -> None:
    for field in fields:
        value = values[field]
        if isinstance(value, datetime):
            values[field] = value.astimezone(UTC)


def _authorization(row: RowMapping) -> OperatorAuthorizationV1:
    values = dict(row)
    _utc(values, "granted_at", "revoked_at", "updated_at")
    values["capability"] = OperatorCapability(values["capability"])
    values["status"] = OperatorAuthorizationStatus(values["status"])
    return OperatorAuthorizationV1(**values)


def _oauth(row: RowMapping) -> OAuthLoginTransactionV1:
    values = dict(row)
    _utc(values, "created_at", "expires_at", "consumed_at")
    values["status"] = OAuthTransactionStatus(values["status"])
    return OAuthLoginTransactionV1(**values)


def _limit(value: int) -> None:
    if type(value) is not int or not 1 <= value <= 1000:
        raise ValueError("cleanup limit must be between 1 and 1000")


class PostgresOAuthLoginTransactionRepository:
    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def serialize_capacity(self) -> None:
        self._connection.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
            {"scope": "gs-i8:oauth-login-capacity"},
        )

    def insert(self, transaction: OAuthLoginTransactionV1) -> None:
        self._connection.execute(oauth.insert().values(**asdict(transaction)))

    def get_by_state_digest(
        self, digest: str, *, lock: bool = False
    ) -> OAuthLoginTransactionV1 | None:
        query = sa.select(oauth).where(oauth.c.state_digest == digest)
        if lock:
            query = query.with_for_update()
        row = self._connection.execute(query).mappings().one_or_none()
        return _oauth(row) if row is not None else None

    def mark_consumed(self, transaction_id: UUID, *, now: datetime) -> bool:
        return (
            self._connection.execute(
                oauth.update()
                .where(
                    oauth.c.oauth_transaction_id == transaction_id,
                    oauth.c.status == "PENDING",
                    oauth.c.expires_at >= now,
                )
                .values(status="CONSUMED", consumed_at=now)
            ).rowcount
            == 1
        )

    def cleanup(
        self, *, now: datetime, limit: int, consumed_retention_seconds: int = 3600
    ) -> int:
        _limit(limit)
        if (
            type(consumed_retention_seconds) is not int
            or consumed_retention_seconds < 1
        ):
            raise ValueError("consumed retention must be a positive integer")
        ids = (
            sa.select(oauth.c.oauth_transaction_id)
            .where(
                sa.or_(
                    sa.and_(oauth.c.status == "PENDING", oauth.c.expires_at < now),
                    sa.and_(
                        oauth.c.status == "CONSUMED",
                        oauth.c.consumed_at
                        < now - timedelta(seconds=consumed_retention_seconds),
                    ),
                )
            )
            .order_by(oauth.c.expires_at, oauth.c.oauth_transaction_id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return self._connection.execute(
            oauth.delete().where(oauth.c.oauth_transaction_id.in_(ids))
        ).rowcount

    def count_pending(self, *, now: datetime) -> int:
        return int(
            self._connection.scalar(
                sa.select(sa.func.count())
                .select_from(oauth)
                .where(oauth.c.status == "PENDING", oauth.c.expires_at >= now)
            )
            or 0
        )

    def evict_oldest_pending(self, *, now: datetime, limit: int) -> int:
        _limit(limit)
        ids = (
            sa.select(oauth.c.oauth_transaction_id)
            .where(oauth.c.status == "PENDING", oauth.c.expires_at >= now)
            .order_by(oauth.c.expires_at, oauth.c.oauth_transaction_id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return self._connection.execute(
            oauth.delete().where(oauth.c.oauth_transaction_id.in_(ids))
        ).rowcount


class PostgresOperatorAuthorizationRepository:
    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def get(self, github_user_id: int) -> OperatorAuthorizationV1 | None:
        positive_id(github_user_id)
        row = (
            self._connection.execute(
                sa.select(authorization).where(
                    authorization.c.github_user_id == github_user_id
                )
            )
            .mappings()
            .one_or_none()
        )
        return _authorization(row) if row is not None else None

    def lock(self, github_user_id: int) -> OperatorAuthorizationV1 | None:
        positive_id(github_user_id)
        # An absent row cannot be locked with FOR UPDATE. This identity-scoped
        # transaction lock serializes first grants as well as subsequent writers.
        self._connection.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"),
            {"identity": f"gs-i8:operator-authorization:{github_user_id}"},
        )
        row = (
            self._connection.execute(
                sa.select(authorization)
                .where(authorization.c.github_user_id == github_user_id)
                .with_for_update()
            )
            .mappings()
            .one_or_none()
        )
        return _authorization(row) if row is not None else None

    def grant(self, github_user_id: int, *, now: datetime) -> OperatorAuthorizationV1:
        positive_id(github_user_id)
        statement = (
            insert(authorization)
            .values(
                github_user_id=github_user_id,
                capability="READ_ONLY_OPERATOR",
                status="ACTIVE",
                version=1,
                granted_at=now,
                revoked_at=None,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=[authorization.c.github_user_id],
                set_={
                    "status": "ACTIVE",
                    "version": authorization.c.version + 1,
                    "granted_at": now,
                    "revoked_at": None,
                    "updated_at": now,
                },
                where=authorization.c.status == "REVOKED",
            )
            .returning(authorization)
        )
        row = self._connection.execute(statement).mappings().one_or_none()
        if row is not None:
            return _authorization(row)
        current = self.get(github_user_id)
        assert current is not None
        return current

    def revoke(
        self, github_user_id: int, *, now: datetime
    ) -> OperatorAuthorizationV1 | None:
        positive_id(github_user_id)
        row = (
            self._connection.execute(
                authorization.update()
                .where(
                    authorization.c.github_user_id == github_user_id,
                    authorization.c.status == "ACTIVE",
                )
                .values(
                    status="REVOKED",
                    version=authorization.c.version + 1,
                    revoked_at=now,
                    updated_at=now,
                )
                .returning(authorization)
            )
            .mappings()
            .one_or_none()
        )
        return _authorization(row) if row is not None else self.get(github_user_id)

    def list(self) -> tuple[OperatorAuthorizationV1, ...]:
        return tuple(
            _authorization(row)
            for row in self._connection.execute(
                sa.select(authorization).order_by(authorization.c.github_user_id)
            ).mappings()
        )


class PostgresOperatorSessionRepository:
    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def create(self, value: OperatorSessionV1) -> None:
        self._connection.execute(session.insert().values(**asdict(value)))

    def get_by_token_digest(
        self, digest: str, *, lock: bool = False
    ) -> OperatorSessionV1 | None:
        query = sa.select(session).where(session.c.session_token_digest == digest)
        if lock:
            query = query.with_for_update()
        row = self._connection.execute(query).mappings().one_or_none()
        if row is None:
            return None
        return self._from_row(row)

    def get(self, session_id: UUID, *, lock: bool = False) -> OperatorSessionV1 | None:
        query = sa.select(session).where(session.c.session_id == session_id)
        if lock:
            query = query.with_for_update()
        row = self._connection.execute(query).mappings().one_or_none()
        return self._from_row(row) if row is not None else None

    def list_active(
        self, github_user_id: int, *, lock: bool = False
    ) -> tuple[OperatorSessionV1, ...]:
        query = (
            sa.select(session)
            .where(
                session.c.github_user_id == github_user_id,
                session.c.revoked_at.is_(None),
            )
            .order_by(session.c.session_id)
        )
        if lock:
            query = query.with_for_update()
        return tuple(
            self._from_row(row) for row in self._connection.execute(query).mappings()
        )

    @staticmethod
    def _from_row(row: RowMapping) -> OperatorSessionV1:
        values = dict(row)
        _utc(
            values,
            "created_at",
            "last_seen_at",
            "idle_expires_at",
            "absolute_expires_at",
            "revoked_at",
        )
        return OperatorSessionV1(**values)

    def revoke(self, session_id: UUID, *, now: datetime) -> bool:
        return (
            self._connection.execute(
                session.update()
                .where(
                    session.c.session_id == session_id, session.c.revoked_at.is_(None)
                )
                .values(revoked_at=now, version=session.c.version + 1)
            ).rowcount
            == 1
        )

    def touch(
        self,
        session_id: UUID,
        *,
        expected_version: int,
        last_seen_at: datetime,
        idle_expires_at: datetime,
    ) -> bool:
        return (
            self._connection.execute(
                session.update()
                .where(
                    session.c.session_id == session_id,
                    session.c.version == expected_version,
                    session.c.revoked_at.is_(None),
                    session.c.absolute_expires_at >= idle_expires_at,
                )
                .values(
                    last_seen_at=last_seen_at,
                    idle_expires_at=idle_expires_at,
                    version=session.c.version + 1,
                )
            ).rowcount
            == 1
        )

    def revoke_all_active(self, github_user_id: int, *, now: datetime) -> int:
        rows = self.list_active(github_user_id, lock=True)
        return sum(self.revoke(row.session_id, now=now) for row in rows)

    def cleanup(self, *, now: datetime, limit: int, retention_seconds: int) -> int:
        _limit(limit)
        if type(retention_seconds) is not int or retention_seconds < 1:
            raise ValueError("session retention must be a positive integer")
        cutoff = now - timedelta(seconds=retention_seconds)
        ids = (
            sa.select(session.c.session_id)
            .where(
                sa.or_(
                    session.c.revoked_at <= cutoff,
                    session.c.idle_expires_at <= cutoff,
                    session.c.absolute_expires_at <= cutoff,
                )
            )
            .order_by(session.c.session_id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return self._connection.execute(
            session.delete().where(session.c.session_id.in_(ids))
        ).rowcount


class PostgresOperatorAuditRepository:
    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def append(self, event: OperatorAuditEventV1) -> None:
        self._connection.execute(audit.insert().values(**asdict(event)))
