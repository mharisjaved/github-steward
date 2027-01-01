"""The commands of GitHub Steward: JSON for programs, and text for a person who checks."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from threading import current_thread, main_thread
from typing import Any, NoReturn

import sqlalchemy as sa

from github_steward.adapters.canonicalization.rfc8785 import envelope_payload
from github_steward.adapters.github.public_evidence import PublicGitHubEvidenceAdapter
from github_steward.adapters.github.public_rest import PublicGitHubRestClient
from github_steward.adapters.postgres.unit_of_work import PostgresUnitOfWork
from github_steward.application.local_processing import SyntheticReceiptService
from github_steward.application.operator_admin import OperatorAdminService
from github_steward.application.preparedness import (
    CoherentRecordedAcquisitionService,
    DeterministicPreparednessPipeline,
)
from github_steward.application.public_acquisition import (
    AcquisitionResult,
    PublicPullRequestAcquisitionService,
)
from github_steward.application.public_assessment import (
    PublicAssessmentResult,
    PublicPullRequestAssessmentService,
    public_configuration_digest,
)
from github_steward.application.public_report import markdown_report, terminal_text
from github_steward.domain.acquisition import (
    AcquisitionError,
    AcquisitionOutcome,
    RepositoryTarget,
)
from github_steward.domain.errors import DomainValidationError
from github_steward.domain.operator_identity import OperatorAuthorizationV1, positive_id
from github_steward.domain.preparedness import RequiredCheck, RequiredStatus
from github_steward.infrastructure.clock import SystemClock

_DATABASE_ADVICE = (
    "the database could not be used; check GITHUB_STEWARD_DATABASE_URL "
    "and run 'alembic upgrade head'"
)
_REPORT_FAILED = "the report file could not be written"


def _database() -> sa.Engine:
    """Read the address. A wrong one can hold a password, so no message repeats it."""

    address = os.environ.get("GITHUB_STEWARD_DATABASE_URL")
    if not address:
        raise RuntimeError("GITHUB_STEWARD_DATABASE_URL is required")
    try:
        return sa.create_engine(address, pool_pre_ping=True, hide_parameters=True)
    except (ValueError, ImportError, sa.exc.SQLAlchemyError):
        # A part of the password can be taken for the port; `postgresql://` alone asks
        # for a driver that is not installed.
        raise RuntimeError(
            "GITHUB_STEWARD_DATABASE_URL is not a usable address; "
            "it starts with postgresql+psycopg://"
        ) from None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="github-steward")
    commands = parser.add_subparsers(dest="command", required=True)
    acquire = commands.add_parser("acquire-public-pr")
    check = commands.add_parser(
        "check-public-pr",
        help="say whether one public pull request is ready for human review",
    )
    for command in (acquire, check):
        command.add_argument("--owner", required=True)
        command.add_argument("--repo", required=True)
        command.add_argument("--pull", required=True, type=int)
    check.add_argument(
        "--require-check",
        action="append",
        default=[],
        type=_required_check,
        metavar="APP_ID:NAME",
        help="judge only named checks and statuses; may be repeated",
    )
    check.add_argument(
        "--require-status",
        action="append",
        default=[],
        type=_required_status,
        metavar="CONTEXT",
        help="judge only named checks and statuses; may be repeated",
    )
    check.add_argument(
        "--report",
        metavar="FILE",
        help="also add the answer to this file, as Markdown for people",
    )
    check.add_argument(
        "--json",
        action="store_true",
        help="give JSON in a terminal too, as a pipe or a file always gets it",
    )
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


def _required_check(raw: str) -> RequiredCheck:
    app_id, separator, name = raw.partition(":")
    try:
        if not separator:
            raise ValueError
        return RequiredCheck(int(app_id), name)
    except (ValueError, DomainValidationError) as exc:
        raise argparse.ArgumentTypeError("use APP_ID:NAME, such as 15368:lint") from exc


def _required_status(raw: str) -> RequiredStatus:
    try:
        return RequiredStatus(raw)
    except DomainValidationError as exc:
        raise argparse.ArgumentTypeError("status context must not be empty") from exc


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
    engine = _database()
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
    try:
        engine = _database()
    except RuntimeError as exc:
        raise AcquisitionError(
            AcquisitionOutcome.PERSISTENCE_FAILURE, str(exc)
        ) from None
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


def _check(
    target: RepositoryTarget,
    checks: Sequence[RequiredCheck],
    statuses: Sequence[RequiredStatus],
    hold: Callable[[], None],
) -> PublicAssessmentResult:
    engine = _database()
    try:
        with engine.connect() as connection:
            # Fail before spending GitHub requests, also when the tables are missing.
            connection.execute(sa.text("SELECT 1 FROM preparedness_profile LIMIT 0"))
        token = os.environ.get("GITHUB_STEWARD_TOKEN") or None
        with PublicGitHubRestClient(token=token) as github:
            clock = SystemClock()
            pipeline = DeterministicPreparednessPipeline(
                acquisition=CoherentRecordedAcquisitionService(
                    evidence=PublicGitHubEvidenceAdapter(github),
                    clock=clock,
                    envelope_factory=envelope_payload,
                    acquisition_configuration_digest=public_configuration_digest(
                        envelope_payload, signed_in=token is not None
                    ),
                ),
                unit_of_work_factory=lambda: PostgresUnitOfWork(engine),
                evaluation_clock=clock,
                envelope_factory=envelope_payload,
            )
            return PublicPullRequestAssessmentService(
                pipeline=pipeline,
                unit_of_work_factory=lambda: PostgresUnitOfWork(engine),
                envelope_factory=envelope_payload,
                clock=clock,
                before_commit=hold,
                signed_in=token is not None,
            ).assess(target, required_checks=checks, required_statuses=statuses)
    finally:
        engine.dispose()


def _main_check(arguments: argparse.Namespace, hold: Callable[[], None]) -> int:
    """Return 0 for a saved answer, 2 for wrong arguments, otherwise 1."""

    # Python has no output at all when the caller closed it.
    person = not arguments.json and sys.stdout is not None and sys.stdout.isatty()
    try:
        target = RepositoryTarget(arguments.owner, arguments.repo, arguments.pull)
    except DomainValidationError as exc:
        _say_no_answer("INVALID_REQUEST", person)
        print(str(exc), file=sys.stderr)
        return 2
    try:
        # Opened first and only once: a wrong path must not cost GitHub requests.
        path = os.devnull if arguments.report is None else arguments.report
        # Without a buffer, closing it after a stop cannot wait for a reader again.
        report = open(path, "ab", buffering=0)  # noqa: SIM115
    except OSError:
        _say_no_answer("INVALID_REQUEST", person)
        print(_REPORT_FAILED, file=sys.stderr)
        return 1
    result = None
    written = True
    try:
        result = _answer(
            target, arguments.require_check, arguments.require_status, hold, person
        )
        if result is not None:
            print(
                _for_this_terminal(result)
                if person
                else json.dumps(
                    result.as_mapping(), separators=(",", ":"), sort_keys=True
                )
            )
    finally:
        # Also when the check is stopped by hand.
        hold()
        try:
            with report:
                text = (
                    f"## Pull request {target.pull_number}: no answer\n\n"
                    "- the check stopped before it could give one\n\n"
                    if result is None
                    else markdown_report(result)
                )
                rest = memoryview(text.encode("utf-8"))
                while rest:
                    # A pipe can take less than all of it.
                    rest = rest[report.write(rest) :]
        except OSError:
            print(_REPORT_FAILED, file=sys.stderr)
            written = False
        _pass_on_what_was_printed()
    if not written:
        return 1
    return 0 if result is not None and result.assessment is not None else 1


def _answer(
    target: RepositoryTarget,
    checks: Sequence[RequiredCheck],
    statuses: Sequence[RequiredStatus],
    hold: Callable[[], None],
    person: bool,
) -> PublicAssessmentResult | None:
    """Give the answer, or print that there is none, and why."""

    try:
        return _check(target, checks, statuses, hold)
    except DomainValidationError as exc:
        _say_no_answer("INVALID_REQUEST", person)
        print(str(exc), file=sys.stderr)
        return None
    except (RuntimeError, sa.exc.SQLAlchemyError):
        # Driver exceptions may contain credentials or bind values.
        _say_no_answer("PERSISTENCE_FAILURE", person)
        print(_DATABASE_ADVICE, file=sys.stderr)
        return None


def _pass_on_what_was_printed() -> None:
    """Python keeps it until the end for a pipe or a file, where a stop could lose it."""

    if sys.stdout is None:
        return
    try:
        sys.stdout.flush()
    except OSError:
        # Python tries again when it ends, and says then that the output is full or closed.
        pass
    except BaseException:
        # A second stop. Python must not wait for the same reader again when it ends.
        nowhere = os.open(os.devnull, os.O_WRONLY)
        os.dup2(nowhere, sys.stdout.fileno())
        os.close(nowhere)
        raise


def _say_no_answer(outcome: str, person: bool) -> None:
    """The reason in words follows on the error output."""

    print("No answer." if person else f'{{"outcome":"{outcome}"}}')


def _for_this_terminal(result: PublicAssessmentResult) -> str:
    text = terminal_text(result, width=shutil.get_terminal_size().columns)
    # The answer is saved by now. A name that this terminal cannot show must not lose it.
    encoding = sys.stdout.encoding or "utf-8"
    return text.encode(encoding, "replace").decode(encoding)


@contextmanager
def _end_like_by_hand() -> Iterator[Callable[[], None]]:
    """Let SIGTERM stop the check as Ctrl+C does, so that the report is written.

    After the given function is called, the first stop waits until the end of the block.
    A second one never does: whoever reads the report may never come.
    """

    held = False
    stops: list[int] = []

    def hold() -> None:
        nonlocal held
        held = True

    def end(number: int) -> NoReturn:
        if number == signal.SIGINT:
            raise KeyboardInterrupt
        raise SystemExit(128 + number)

    def stop(number: int, _: object) -> None:
        stops.append(number)
        if not held or len(stops) > 1:
            end(number)

    # Python allows this only in the main thread. A caller's own choice stays.
    usual: dict[signal.Signals, Any] = {
        signal.SIGTERM: signal.SIG_DFL,
        signal.SIGINT: signal.default_int_handler,
    }
    replaced = [
        number
        for number, handler in usual.items()
        if current_thread() is main_thread() and signal.getsignal(number) is handler
    ]
    for number in replaced:
        signal.signal(number, stop)
    try:
        yield hold
    finally:
        for number in replaced:
            signal.signal(number, usual[number])
    if stops:
        end(stops[0])


def main(argv: Sequence[str] | None = None) -> int:
    """Run one bounded command and emit exactly one JSON value on stdout.

    Only `check-public-pr` in a terminal writes text for a person instead.
    """

    arguments = _parser().parse_args(argv)
    if arguments.command == "operator":
        try:
            output = _run_operator(
                arguments.operator_command, getattr(arguments, "github_user_id", None)
            )
        except (RuntimeError, ValueError, sa.exc.SQLAlchemyError):
            # Driver exceptions may contain credentials or bind values.
            print('{"outcome":"PERSISTENCE_FAILURE"}')
            print(_DATABASE_ADVICE, file=sys.stderr)
            return 1
        print(json.dumps(output, separators=(",", ":"), sort_keys=True))
        return 0
    if arguments.command == "check-public-pr":
        with _end_like_by_hand() as hold:
            return _main_check(arguments, hold)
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
