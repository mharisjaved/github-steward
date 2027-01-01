"""Explicit synchronous PostgreSQL processing unit of work."""

from __future__ import annotations

from types import TracebackType

from sqlalchemy.engine import Connection, Engine
from sqlalchemy.engine.base import RootTransaction

from github_steward.adapters.postgres.repositories import (
    PostgresAnalysisViewRepository,
    PostgresCanonicalObservationRepository,
    PostgresCurrentObservationPointerRepository,
    PostgresPreparednessAssessmentRepository,
    PostgresPreparednessProfileRepository,
)


class PostgresUnitOfWork:
    """Own exactly one READ COMMITTED transaction and its repositories."""

    observations: PostgresCanonicalObservationRepository
    pointers: PostgresCurrentObservationPointerRepository
    views: PostgresAnalysisViewRepository
    profiles: PostgresPreparednessProfileRepository
    assessments: PostgresPreparednessAssessmentRepository

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._connection: Connection | None = None
        self._transaction: RootTransaction | None = None

    def __enter__(self) -> PostgresUnitOfWork:
        if self._connection is not None:
            raise RuntimeError("unit of work cannot be entered twice")
        connection = self._engine.connect().execution_options(
            isolation_level="READ COMMITTED"
        )
        self._connection = connection
        self._transaction = connection.begin()
        self.observations = PostgresCanonicalObservationRepository(connection)
        self.pointers = PostgresCurrentObservationPointerRepository(connection)
        self.views = PostgresAnalysisViewRepository(connection)
        self.profiles = PostgresPreparednessProfileRepository(connection)
        self.assessments = PostgresPreparednessAssessmentRepository(connection)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        transaction = self._transaction
        connection = self._connection
        try:
            if transaction is not None and transaction.is_active:
                transaction.rollback()
        finally:
            if connection is not None:
                connection.close()
            self._transaction = None
            self._connection = None
        return None

    def commit(self) -> None:
        """Commit the application-owned transaction."""

        transaction = self._require_transaction()
        transaction.commit()

    def rollback(self) -> None:
        """Roll back the application-owned transaction."""

        transaction = self._require_transaction()
        transaction.rollback()

    def _require_transaction(self) -> RootTransaction:
        transaction = self._transaction
        if transaction is None or not transaction.is_active:
            raise RuntimeError("unit of work has no active transaction")
        return transaction
