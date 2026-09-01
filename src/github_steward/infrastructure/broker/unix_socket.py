"""Bounded AF_UNIX interface for broker-owned GitHub read operations."""

from __future__ import annotations

import json
import os
import socket
import stat
import struct
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Protocol, cast

from github_steward.domain.errors import DomainValidationError
from github_steward.domain.github_authorization import (
    GitHubPermissionLevel,
    InstallationAccount,
    InstallationAccountType,
    RepositoryPermissions,
    RepositoryRoute,
    RepositorySelection,
)
from github_steward.domain.runtime import (
    VerifiedAuthorizationRefresh,
    VerifiedInstallationFacts,
    VerifiedRepositoryRelationship,
)
from github_steward.ports.github_authorization import (
    RuntimeBrokerError,
    RuntimeBrokerFailureKind,
)
from github_steward.ports.secrets import OpaqueBearerToken

from .credential_broker import CredentialBrokerError, MintReadTokenResult

PROTOCOL_VERSION: Final = 1
MAX_FRAME_BYTES: Final = 65_536
_HEADER_BYTES: Final = 4


class ReadTokenBroker(Protocol):
    def MintReadToken(self, work_record_id: str) -> MintReadTokenResult: ...


class AuthorizationBroker(Protocol):
    def ObserveAuthorization(
        self, work_record_id: str
    ) -> VerifiedAuthorizationRefresh: ...


@dataclass(frozen=True, slots=True)
class UnixMintReadTokenResult:
    token: OpaqueBearerToken
    repository_id: int
    authorization_version: int
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class UnixPeerIdentity:
    pid: int
    uid: int
    gid: int


class UnixBrokerProtocolError(RuntimeBrokerError):
    """A safe local-protocol error that never incorporates request secrets."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(_protocol_failure_kind(code), code)


def _protocol_failure_kind(code: str) -> RuntimeBrokerFailureKind:
    if code in {"BROKER_UNAVAILABLE", "INTERNAL_ERROR", "UPSTREAM_FAILURE"}:
        return RuntimeBrokerFailureKind.TRANSIENT
    if code in {
        "AUTHORIZATION_NOT_FOUND",
        "AUTHORIZATION_DENIED",
        "INSTALLATION_NOT_FOUND",
        "INSTALLATION_MISMATCH",
        "TOKEN_RESPONSE_REJECTED",
        "AUTHORIZATION_CHANGED",
    }:
        return RuntimeBrokerFailureKind.AUTHORIZATION
    return RuntimeBrokerFailureKind.TERMINAL


class UnixBrokerServer:
    """Serve one bounded local request; no daemon or TCP surface is provided."""

    def __init__(
        self,
        *,
        socket_path: str | Path,
        broker: ReadTokenBroker,
        allowed_uids: frozenset[int],
        allowed_gids: frozenset[int],
        maximum_frame_bytes: int = MAX_FRAME_BYTES,
    ) -> None:
        path = Path(socket_path)
        if not path.is_absolute() or path.name in {"", ".", ".."}:
            raise ValueError("socket_path must be an absolute file path")
        if not allowed_uids or not allowed_gids:
            raise ValueError("at least one allowed UID and GID is required")
        if any(value < 0 for value in (*allowed_uids, *allowed_gids)):
            raise ValueError("UIDs and GIDs must be non-negative")
        if maximum_frame_bytes < 1:
            raise ValueError("maximum_frame_bytes must be positive")
        self._path = path
        self._broker = broker
        self._allowed_uids = allowed_uids
        self._allowed_gids = allowed_gids
        self._maximum_frame_bytes = maximum_frame_bytes

    @property
    def socket_family(self) -> int:
        return socket.AF_UNIX

    def serve_once(self, *, ready: Callable[[], None] | None = None) -> None:
        """Bind, authorize one peer by UID+GID, answer once, and clean up."""

        if self._path.exists() or self._path.is_symlink():
            raise RuntimeError("broker socket path already exists")
        if not self._path.parent.is_dir():
            raise RuntimeError("broker socket parent directory does not exist")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        owned_identity: tuple[int, int] | None = None
        try:
            listener.bind(str(self._path))
            os.chmod(self._path, 0o660)
            path_stat = self._path.lstat()
            owned_identity = (path_stat.st_dev, path_stat.st_ino)
            listener.listen(1)
            if ready is not None:
                ready()
            connection, _ = listener.accept()
            with connection:
                try:
                    peer = _peer_identity(connection)
                    if (
                        peer.uid not in self._allowed_uids
                        or peer.gid not in self._allowed_gids
                    ):
                        raise UnixBrokerProtocolError("PEER_NOT_AUTHORIZED")
                    request = _receive_mapping(
                        connection,
                        maximum_frame_bytes=self._maximum_frame_bytes,
                    )
                    operation, work_record_id = _request(request)
                    if operation == "MINT_READ_TOKEN":
                        result = self._broker.MintReadToken(work_record_id)
                        response: dict[str, object] = {
                            "version": PROTOCOL_VERSION,
                            "token": result.token._authorized_broker_wire_value(),
                            "repository_id": result.repository_id,
                            "authorization_version": result.authorization_version,
                            "expires_at": _format_utc_expiry(result.expires_at),
                        }
                    else:
                        observation = cast(
                            AuthorizationBroker, self._broker
                        ).ObserveAuthorization(work_record_id)
                        response = {
                            "version": PROTOCOL_VERSION,
                            "authorization": _authorization_mapping(observation),
                        }
                except CredentialBrokerError as exc:
                    response = {
                        "version": PROTOCOL_VERSION,
                        "error": exc.code.value,
                    }
                except UnixBrokerProtocolError as exc:
                    response = {"version": PROTOCOL_VERSION, "error": exc.code}
                except Exception:
                    response = {
                        "version": PROTOCOL_VERSION,
                        "error": "INTERNAL_ERROR",
                    }
                _send_mapping(
                    connection,
                    response,
                    maximum_frame_bytes=self._maximum_frame_bytes,
                )
        finally:
            listener.close()
            self._unlink_owned_socket(owned_identity)

    def _unlink_owned_socket(self, owned_identity: tuple[int, int] | None) -> None:
        if owned_identity is None:
            return
        try:
            path_stat = self._path.lstat()
        except FileNotFoundError:
            return
        if (
            stat.S_ISSOCK(path_stat.st_mode)
            and (path_stat.st_dev, path_stat.st_ino) == owned_identity
        ):
            self._path.unlink()


class UnixBrokerClient:
    """Strict version-1 client used by the authenticated acquisition boundary."""

    def __init__(
        self,
        *,
        socket_path: str | Path,
        maximum_frame_bytes: int = MAX_FRAME_BYTES,
    ) -> None:
        path = Path(socket_path)
        if not path.is_absolute():
            raise ValueError("socket_path must be absolute")
        if maximum_frame_bytes < 1:
            raise ValueError("maximum_frame_bytes must be positive")
        self._path = path
        self._maximum_frame_bytes = maximum_frame_bytes

    @property
    def socket_family(self) -> int:
        return socket.AF_UNIX

    def MintReadToken(self, work_record_id: str) -> UnixMintReadTokenResult:
        response = self._exchange("MINT_READ_TOKEN", work_record_id)
        _raise_error_response(response)
        if set(response) != {
            "version",
            "token",
            "repository_id",
            "authorization_version",
            "expires_at",
        }:
            raise UnixBrokerProtocolError("MALFORMED_RESPONSE")
        version = response["version"]
        token = response["token"]
        repository_id = response["repository_id"]
        authorization_version = response["authorization_version"]
        expires_at = _parse_utc_expiry(response["expires_at"])
        if (
            isinstance(version, bool)
            or version != PROTOCOL_VERSION
            or not isinstance(token, str)
            or token == ""
            or isinstance(repository_id, bool)
            or not isinstance(repository_id, int)
            or repository_id < 1
            or isinstance(authorization_version, bool)
            or not isinstance(authorization_version, int)
            or authorization_version < 1
        ):
            raise UnixBrokerProtocolError("MALFORMED_RESPONSE")
        return UnixMintReadTokenResult(
            OpaqueBearerToken(token),
            repository_id,
            authorization_version,
            expires_at,
        )

    def ObserveAuthorization(self, work_record_id: str) -> VerifiedAuthorizationRefresh:
        """Return only strictly validated secret-free authorization facts."""

        response = self._exchange("OBSERVE_AUTHORIZATION", work_record_id)
        _raise_error_response(response)
        if set(response) != {"version", "authorization"} or (
            response["version"] != PROTOCOL_VERSION
            or isinstance(response["version"], bool)
        ):
            raise UnixBrokerProtocolError("MALFORMED_RESPONSE")
        return _parse_authorization(response["authorization"])

    def _exchange(self, operation: str, work_record_id: str) -> dict[str, object]:
        request = {
            "version": PROTOCOL_VERSION,
            "operation": operation,
            "work_record_id": work_record_id,
        }
        connection: socket.socket | None = None
        try:
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connection.connect(str(self._path))
            _send_mapping(
                connection,
                request,
                maximum_frame_bytes=self._maximum_frame_bytes,
            )
            response = _receive_mapping(
                connection,
                maximum_frame_bytes=self._maximum_frame_bytes,
            )
        except OSError as exc:
            raise UnixBrokerProtocolError("BROKER_UNAVAILABLE") from exc
        finally:
            if connection is not None:
                connection.close()
        return response


def _raise_error_response(response: dict[str, object]) -> None:
    if set(response) != {"version", "error"}:
        return
    if response.get("version") != PROTOCOL_VERSION or not isinstance(
        response.get("error"), str
    ):
        raise UnixBrokerProtocolError("MALFORMED_RESPONSE")
    raise UnixBrokerProtocolError(str(response["error"]))


def _parse_authorization(value: object) -> VerifiedAuthorizationRefresh:
    authorization = _strict_mapping(value, frozenset({"installation", "repositories"}))
    installation = _strict_mapping(
        authorization["installation"],
        frozenset(
            {
                "installation_id",
                "app_id",
                "account_id",
                "account_type",
                "permissions",
                "repository_selection",
                "suspended_at",
                "observed_at",
                "response_digest",
            }
        ),
    )
    repositories = authorization["repositories"]
    if not isinstance(repositories, list):
        raise UnixBrokerProtocolError("MALFORMED_RESPONSE")
    try:
        installation_facts = VerifiedInstallationFacts(
            installation_id=_positive_wire_integer(installation["installation_id"]),
            app_id=_positive_wire_integer(installation["app_id"]),
            account=InstallationAccount(
                _positive_wire_integer(installation["account_id"]),
                InstallationAccountType(_wire_string(installation["account_type"])),
            ),
            permissions=_parse_permissions(installation["permissions"]),
            repository_selection=RepositorySelection(
                _wire_string(installation["repository_selection"])
            ),
            suspended_at=(
                None
                if installation["suspended_at"] is None
                else _parse_utc_expiry(installation["suspended_at"])
            ),
            observed_at=_parse_utc_expiry(installation["observed_at"]),
            response_digest=_wire_digest(installation["response_digest"]),
        )
        relationships = tuple(
            _parse_repository_relationship(item) for item in repositories
        )
        return VerifiedAuthorizationRefresh(installation_facts, relationships)
    except (DomainValidationError, ValueError) as exc:
        raise UnixBrokerProtocolError("MALFORMED_RESPONSE") from exc


def _parse_repository_relationship(value: object) -> VerifiedRepositoryRelationship:
    item = _strict_mapping(
        value,
        frozenset(
            {
                "repository_id",
                "route_owner",
                "route_repository",
                "expected_authorization_version",
                "selected",
                "installation_id",
                "installation_account_id",
                "permissions",
                "response_digest",
            }
        ),
    )
    selected = item["selected"]
    if not isinstance(selected, bool):
        raise UnixBrokerProtocolError("MALFORMED_RESPONSE")
    return VerifiedRepositoryRelationship(
        repository_id=_positive_wire_integer(item["repository_id"]),
        route=RepositoryRoute(
            _wire_string(item["route_owner"]),
            _wire_string(item["route_repository"]),
        ),
        expected_authorization_version=_nonnegative_wire_integer(
            item["expected_authorization_version"]
        ),
        selected=selected,
        installation_id=_positive_wire_integer(item["installation_id"]),
        installation_account_id=_positive_wire_integer(item["installation_account_id"]),
        permissions=_parse_permissions(item["permissions"]),
        response_digest=_wire_digest(item["response_digest"]),
    )


def _parse_permissions(value: object) -> RepositoryPermissions:
    item = _strict_mapping(
        value, frozenset({"metadata", "pull_requests", "checks", "statuses"})
    )
    return RepositoryPermissions(
        GitHubPermissionLevel(_wire_string(item["metadata"])),
        GitHubPermissionLevel(_wire_string(item["pull_requests"])),
        GitHubPermissionLevel(_wire_string(item["checks"])),
        GitHubPermissionLevel(_wire_string(item["statuses"])),
    )


def _strict_mapping(value: object, keys: frozenset[str]) -> dict[str, object]:
    if not isinstance(value, dict) or set(value) != keys:
        raise UnixBrokerProtocolError("MALFORMED_RESPONSE")
    return cast(dict[str, object], value)


def _wire_string(value: object) -> str:
    if not isinstance(value, str) or value == "" or value != value.strip():
        raise UnixBrokerProtocolError("MALFORMED_RESPONSE")
    return value


def _wire_digest(value: object) -> str:
    result = _wire_string(value)
    if len(result) != 64 or any(
        character not in "0123456789abcdef" for character in result
    ):
        raise UnixBrokerProtocolError("MALFORMED_RESPONSE")
    return result


def _nonnegative_wire_integer(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise UnixBrokerProtocolError("MALFORMED_RESPONSE")
    return value


def _positive_wire_integer(value: object) -> int:
    result = _nonnegative_wire_integer(value)
    if result == 0:
        raise UnixBrokerProtocolError("MALFORMED_RESPONSE")
    return result


def _peer_identity(connection: socket.socket) -> UnixPeerIdentity:
    option = getattr(socket, "SO_PEERCRED", None)
    if option is None:
        raise UnixBrokerProtocolError("PEER_CREDENTIALS_UNAVAILABLE")
    try:
        raw = connection.getsockopt(socket.SOL_SOCKET, option, struct.calcsize("3i"))
        pid, uid, gid = struct.unpack("3i", raw)
    except (OSError, struct.error) as exc:
        raise UnixBrokerProtocolError("PEER_CREDENTIALS_UNAVAILABLE") from exc
    if pid < 1 or uid < 0 or gid < 0:
        raise UnixBrokerProtocolError("PEER_CREDENTIALS_INVALID")
    return UnixPeerIdentity(pid, uid, gid)


def _format_utc_expiry(value: datetime) -> str:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() != UTC.utcoffset(value)
    ):
        raise UnixBrokerProtocolError("INVALID_BROKER_RESULT")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_utc_expiry(value: object) -> datetime:
    if not isinstance(value, str) or value == "" or value != value.strip():
        raise UnixBrokerProtocolError("MALFORMED_RESPONSE")
    if not value.endswith("Z"):
        raise UnixBrokerProtocolError("MALFORMED_RESPONSE")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise UnixBrokerProtocolError("MALFORMED_RESPONSE") from exc
    if (
        parsed.tzinfo is None
        or parsed.utcoffset() != UTC.utcoffset(parsed)
        or _format_utc_expiry(parsed) != value
    ):
        raise UnixBrokerProtocolError("MALFORMED_RESPONSE")
    return parsed.astimezone(UTC)


def _request(value: dict[str, object]) -> tuple[str, str]:
    if set(value) == {"version", "work_record_id"}:
        operation: object = "MINT_READ_TOKEN"
    elif set(value) == {"version", "operation", "work_record_id"}:
        operation = value["operation"]
    else:
        raise UnixBrokerProtocolError("UNKNOWN_OR_MISSING_FIELD")
    version = value["version"]
    work_record_id = value["work_record_id"]
    if isinstance(version, bool) or version != PROTOCOL_VERSION:
        raise UnixBrokerProtocolError("UNSUPPORTED_VERSION")
    if operation not in {"MINT_READ_TOKEN", "OBSERVE_AUTHORIZATION"}:
        raise UnixBrokerProtocolError("UNSUPPORTED_OPERATION")
    if (
        not isinstance(work_record_id, str)
        or work_record_id == ""
        or len(work_record_id.encode("utf-8")) > 256
        or "\x00" in work_record_id
    ):
        raise UnixBrokerProtocolError("INVALID_WORK_RECORD_ID")
    return str(operation), work_record_id


def _request_work_record_id(value: dict[str, object]) -> str:
    """Compatibility parser retained for version-1 protocol tests."""

    return _request(value)[1]


def _authorization_mapping(value: VerifiedAuthorizationRefresh) -> dict[str, object]:
    installation = value.installation
    return {
        "installation": {
            "installation_id": installation.installation_id,
            "app_id": installation.app_id,
            "account_id": installation.account.account_id,
            "account_type": installation.account.account_type.value,
            "permissions": _permissions_mapping(installation.permissions),
            "repository_selection": installation.repository_selection.value,
            "suspended_at": (
                None
                if installation.suspended_at is None
                else _format_utc_expiry(installation.suspended_at)
            ),
            "observed_at": _format_utc_expiry(installation.observed_at),
            "response_digest": installation.response_digest,
        },
        "repositories": [
            {
                "repository_id": item.repository_id,
                "route_owner": item.route.owner,
                "route_repository": item.route.repository,
                "expected_authorization_version": (item.expected_authorization_version),
                "selected": item.selected,
                "installation_id": item.installation_id,
                "installation_account_id": item.installation_account_id,
                "permissions": _permissions_mapping(item.permissions),
                "response_digest": item.response_digest,
            }
            for item in value.repositories
        ],
    }


def _permissions_mapping(value: RepositoryPermissions) -> dict[str, object]:
    return {
        "metadata": value.metadata.value,
        "pull_requests": value.pull_requests.value,
        "checks": value.checks.value,
        "statuses": value.statuses.value,
    }


def _receive_mapping(
    connection: socket.socket,
    *,
    maximum_frame_bytes: int,
) -> dict[str, object]:
    header = _receive_exact(connection, _HEADER_BYTES)
    length = struct.unpack("!I", header)[0]
    if length < 1 or length > maximum_frame_bytes:
        raise UnixBrokerProtocolError("FRAME_SIZE_REJECTED")
    raw = _receive_exact(connection, length)
    try:
        extra = connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
    except (BlockingIOError, ConnectionResetError):
        extra = b""
    if extra:
        raise UnixBrokerProtocolError("MULTIPLE_REQUESTS_REJECTED")
    try:
        text = raw.decode("utf-8", errors="strict")
        value = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_pairs,
            parse_float=_reject_json_number,
            parse_constant=_reject_json_number,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise UnixBrokerProtocolError("MALFORMED_JSON") from exc
    if not isinstance(value, dict):
        raise UnixBrokerProtocolError("MALFORMED_JSON")
    return value


def _send_mapping(
    connection: socket.socket,
    value: dict[str, object],
    *,
    maximum_frame_bytes: int,
) -> None:
    raw = json.dumps(
        value,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
    if len(raw) > maximum_frame_bytes:
        raise UnixBrokerProtocolError("FRAME_SIZE_REJECTED")
    connection.sendall(struct.pack("!I", len(raw)) + raw)


def _receive_exact(connection: socket.socket, length: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < length:
        chunk = connection.recv(length - len(chunks))
        if chunk == b"":
            raise UnixBrokerProtocolError("TRUNCATED_FRAME")
        chunks.extend(chunk)
    return bytes(chunks)


def _reject_duplicate_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_json_number(_: str) -> object:
    raise ValueError("unsupported JSON number")
