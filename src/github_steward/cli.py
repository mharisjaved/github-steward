"""Small machine-readable operator interface for GitHub Steward."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence

import sqlalchemy as sa

from github_steward.adapters.canonicalization.rfc8785 import envelope_payload
from github_steward.adapters.github.public_rest import PublicGitHubRestClient
from github_steward.adapters.postgres.unit_of_work import PostgresUnitOfWork
from github_steward.application.local_processing import SyntheticReceiptService
from github_steward.application.operator_admin import OperatorAdminService
from github_steward.application.public_acquisition import (
    AcquisitionResult,
    PublicPullRequestAcquisitionService,
)
from github_steward.domain.acquisition import (
    AcquisitionError,
    AcquisitionOutcome,
    RepositoryTarget,
)
from github_steward.domain.errors import DomainValidationError
from github_steward.domain.operator_identity import OperatorAuthorizationV1, positive_id
from github_steward.infrastructure.clock import SystemClock


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="github-steward")
    commands = parser.add_subparsers(dest="command", required=True)
    acquire = commands.add_parser("acquire-public-pr")
    acquire.add_argument("--owner", required=True)
    acquire.add_argument("--repo", required=True)
    acquire.add_argument("--pull", required=True, type=int)
    operator = commands.add_parser("operator")
    operator_commands = operator.add_subparsers(dest="operator_command", required=True)
    for name in ("grant", "revoke"):
        subcommand = operator_commands.add_parser(name)
        subcommand.add_argument("--github-user-id", required=True, type=_positive_id)
    operator_commands.add_parser("list")
    return parser


def _positive_id(raw: str) -> int:
    try:
        value = int(raw)
        positive_id(value)
    except (ValueError, DomainValidationError) as exc:
        raise argparse.ArgumentTypeError(
            "GitHub user ID must be a positive bigint"
        ) from exc
    return value


def _operator_facts(value: OperatorAuthorizationV1) -> dict[str, object]:
    return {
        "github_user_id": value.github_user_id,
        "capability": value.capability.value,
        "status": value.status.value,
        "version": value.version,
        "granted_at": value.granted_at.isoformat(),
        "revoked_at": value.revoked_at.isoformat() if value.revoked_at else None,
        "updated_at": value.updated_at.isoformat(),
    }


def _run_operator(command: str, github_user_id: int | None) -> dict[str, object]:
    database_url = os.environ.get("GITHUB_STEWARD_DATABASE_URL")
    if not database_url:
        raise RuntimeError("operator database is not configured")
    engine = sa.create_engine(database_url, pool_pre_ping=True, hide_parameters=True)
    try:
        service = OperatorAdminService(
            unit_of_work_factory=lambda: PostgresUnitOfWork(engine), clock=SystemClock()
        )
        if command == "list":
            return {"operators": [_operator_facts(value) for value in service.list()]}
        assert github_user_id is not None
        value = (
            service.grant(github_user_id)
            if command == "grant"
            else service.revoke(github_user_id)
        )
        return {"operator": _operator_facts(value) if value else None}
    finally:
        engine.dispose()


def _run(target: RepositoryTarget) -> AcquisitionResult:
    database_url = os.environ.get("GITHUB_STEWARD_DATABASE_URL")
    if not database_url:
        raise AcquisitionError(
            AcquisitionOutcome.PERSISTENCE_FAILURE,
            "GITHUB_STEWARD_DATABASE_URL is required",
        )
    engine = sa.create_engine(database_url, pool_pre_ping=True)
    try:
        with PublicGitHubRestClient() as github:
            receipt = SyntheticReceiptService(
                unit_of_work_factory=lambda: PostgresUnitOfWork(engine),
                clock=SystemClock(),
                envelope_factory=envelope_payload,
            )
            service = PublicPullRequestAcquisitionService(
                github=github,
                receipt=receipt,
                envelope_factory=envelope_payload,
            )
            return service.acquire(target)
    finally:
        engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    """Run one bounded command and emit exactly one JSON value on stdout."""

    arguments = _parser().parse_args(argv)
    if arguments.command == "operator":
        try:
            output = _run_operator(
                arguments.operator_command, getattr(arguments, "github_user_id", None)
            )
        except (RuntimeError, ValueError, sa.exc.SQLAlchemyError):
            # Driver/configuration exceptions may contain credentials or bind values.
            print('{"outcome":"PERSISTENCE_FAILURE"}')
            print("operator command failed", file=sys.stderr)
            return 1
        print(json.dumps(output, separators=(",", ":"), sort_keys=True))
        return 0
    try:
        target = RepositoryTarget(arguments.owner, arguments.repo, arguments.pull)
        result = _run(target)
    except (AcquisitionError, DomainValidationError) as exc:
        outcome = (
            exc.outcome.value
            if isinstance(exc, AcquisitionError)
            else AcquisitionOutcome.MALFORMED_RESPONSE.value
        )
        print(
            json.dumps(
                {
                    "outcome": outcome,
                    "repository": f"{arguments.owner}/{arguments.repo}",
                    "pull_request_number": arguments.pull,
                },
                separators=(",", ":"),
                sort_keys=True,
            )
        )
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result.as_mapping(), separators=(",", ":"), sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
