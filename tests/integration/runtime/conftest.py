"""Share or create the strict disposable PostgreSQL runtime test database."""

from __future__ import annotations

import importlib.util
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import Engine

_PATH = Path(__file__).parents[1] / "postgres" / "conftest.py"
_SPEC = importlib.util.spec_from_file_location("_gs_i7_postgres_fixtures", _PATH)
if _SPEC is None or _SPEC.loader is None:  # pragma: no cover - import invariant
    raise RuntimeError("PostgreSQL fixture module could not be loaded")
_MODULE = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _MODULE
_SPEC.loader.exec_module(_MODULE)
_HELPERS: Any = _MODULE


@pytest.fixture(scope="session")
def postgres_database_url() -> Iterator[str]:
    """Reuse the sibling fixture when active, otherwise own the same lifecycle."""

    existing = os.environ.get("GS_TEST_DATABASE_URL")
    if existing is not None:
        yield existing
        return
    _HELPERS._assert_admin_capabilities(_HELPERS._verify_admin())
    if _HELPERS._matching_database_count() != 0:
        raise RuntimeError("GS-I2 disposable databases exist before runtime tests")
    name, runtime_url = _HELPERS._create_database()
    os.environ["GS_TEST_DATABASE_URL"] = runtime_url
    try:
        command.upgrade(Config("alembic.ini"), "head")
        yield runtime_url
    finally:
        os.environ.pop("GS_TEST_DATABASE_URL", None)
        _HELPERS._drop_database(name)
        if _HELPERS._matching_database_count() != 0:
            raise RuntimeError("runtime disposable database cleanup was incomplete")


@pytest.fixture(scope="session")
def postgres_engine(postgres_database_url: str) -> Iterator[Engine]:
    engine = sa.create_engine(postgres_database_url, poolclass=sa.pool.NullPool)
    try:
        yield engine
    finally:
        engine.dispose()
