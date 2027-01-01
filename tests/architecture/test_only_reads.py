"""Nothing in the program can write to GitHub, and nothing stores a secret."""

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

from github_steward.adapters.postgres.metadata import metadata

SRC = Path(__file__).parents[2] / "src/github_steward"
WRITES = {"delete", "patch", "post", "put"}
# They send requests, or start a program that can.
SENDERS = {
    *(
        "aiohttp",
        "asyncio",
        "ftplib",
        "github",
        "http",
        "httpcore",
        "httpx",
        "requests",
    ),
    *("smtplib", "socket", "ssl", "subprocess", "urllib3"),
    # These can load or start any of them.
    *("ctypes", "importlib", "multiprocessing", "pty", "runpy"),
}
STARTS = ("exec", "fork", "popen", "posix_spawn", "spawn", "system")
LOADS = {"__import__", "eval", "exec"}
SECRETS = {
    *("access_token", "app_jwt", "authorization", "authorization_header"),
    *("bearer_token", "client_secret", "csrf_token", "github_token"),
    *("installation_token", "jwt", "password", "private_key", "private_key_pem"),
    *("refresh_token", "secret", "session_token", "token", "webhook_secret"),
}


def _writes(source: str) -> Iterator[str]:
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant):
            value = node.value
            text = value.decode("latin-1") if isinstance(value, bytes) else str(value)
            if text.lower() in WRITES:
                yield f"line {node.lineno}: {value!r}"
        if isinstance(node, ast.Attribute) and node.attr.lower() in WRITES:
            yield f"line {node.lineno}: .{node.attr}"


def _senders(source: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "os":
                names.add(f"os.{node.attr}")
        elif isinstance(node, ast.Name) and node.id in LOADS:
            names.add(node.id)
    return {
        name
        for name in names
        if name.split(".")[0] in SENDERS | LOADS
        or name.startswith(("urllib.request", *(f"os.{start}" for start in STARTS)))
    }


def _sources() -> dict[str, str]:
    return {
        path.relative_to(SRC).as_posix(): path.read_text() for path in SRC.rglob("*.py")
    }


def test_no_code_names_a_request_that_writes() -> None:
    found = {name: list(_writes(source)) for name, source in _sources().items()}
    assert not {name: lines for name, lines in found.items() if lines}


def test_only_the_reader_of_github_can_send_a_request() -> None:
    found = {name for name, source in _sources().items() if _senders(source)}
    # The second one only reads the headers of an answer.
    assert found == {"adapters/github/public_rest.py", "adapters/github/wire_format.py"}


@pytest.mark.parametrize(
    "line",
    [
        "client.post(url)",
        "client.request('POST', url)",
        "client.build_request(method='patch', url=url)",
        "send = client.delete",
        "client.request(b'POST', url)",
        "client.request(HTTPMethod.POST, url)",
    ],
)
def test_control_a_request_that_writes_is_seen(line: str) -> None:
    assert list(_writes(line))


@pytest.mark.parametrize(
    "line",
    [
        "import httpx",
        "from urllib.request import urlopen",
        "from urllib import request",
        "os.system('curl')",
        "from os import execvp",
        "import importlib",
        "__import__('httpx')",
    ],
)
def test_control_a_sender_is_seen(line: str) -> None:
    assert _senders(line)
    assert not _senders("from urllib.parse import urlsplit\nos.environ.get('A')")


def test_no_table_has_a_column_for_a_secret() -> None:
    assert not {
        f"{table.name}.{column.name}"
        for table in metadata.tables.values()
        for column in table.columns
        if column.name.lower() in SECRETS
    }


def test_no_saved_object_has_a_field_for_a_secret() -> None:
    found = set()
    for name, source in _sources().items():
        if not name.startswith(("domain/", "ports/", "adapters/postgres/")):
            continue
        for node in ast.walk(ast.parse(source)):
            if (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id.lower() in SECRETS
            ):
                found.add(f"{name}: {node.target.id}")
    assert not found
