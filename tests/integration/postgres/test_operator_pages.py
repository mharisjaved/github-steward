"""Operator pages on a real database: another time zone, and an outage at any moment."""

from collections.abc import Iterator
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from tests.operator_site import NOW, PULL, add_assessment, build_site, in_zone, tables


@pytest.fixture(autouse=True)
def _leave_no_open_repository(postgres_engine: Engine) -> Iterator[None]:
    """All tests share one database, and others count the repositories in it."""

    table = tables.repository_authorization
    with postgres_engine.connect() as connection:
        before = list(connection.scalars(sa.select(table.c.repository_id)))
    yield
    with postgres_engine.begin() as connection:
        connection.execute(
            table.update()
            .where(table.c.repository_id.not_in(before))
            .values(
                repository_selected=False,
                capability="REPOSITORY_NOT_SELECTED",
                authorization_version=table.c.authorization_version + 1,
            )
        )


@pytest.mark.parametrize("zone", ["UTC", "Asia/Karachi", "America/New_York"])
def test_an_assessment_is_shown_in_every_time_zone(
    postgres_engine: Engine, zone: str
) -> None:
    engine = in_zone(postgres_engine, zone)
    site = build_site(engine)
    add_assessment(engine, site, {"reason_codes": ["EVIDENCE_INCOMPLETE"]})
    with engine.begin() as connection:
        connection.execute(
            tables.scheduled_refresh.insert().values(
                scheduled_refresh_id=uuid4(),
                provider="github",
                target_kind="REPOSITORY",
                repository_id=site.repository_id,
                requested_generation=1,
                materialized_generation=1,
                settled_generation=1,
                next_due_at=NOW,
                not_before_at=NOW,
                last_success_at=NOW,
            )
        )
    path = f"/repositories/{site.repository_id}/pulls"

    repository = site.request("GET", f"/repositories/{site.repository_id}")
    pulls, pull = site.request("GET", path), site.request("GET", f"{path}/{PULL}")

    assert (pulls.status_code, pull.status_code) == (200, 200)
    # Sealed and assessed; authorization updated and last reconciliation.
    assert pull.text.count("<dd>2026-09-20T12:00:00+00:00</dd>") == 2
    assert repository.text.count("<dd>2026-09-20T12:00:00+00:00</dd>") == 2


# One page asks the database four times: session, form secret, session upkeep, data.
@pytest.mark.parametrize(
    ("path", "working"),
    [("/", 0), *(("/repositories", working) for working in range(4))],
)
def test_an_outage_is_an_error_and_never_a_sign_out(
    postgres_engine: Engine, path: str, working: int
) -> None:
    unreachable = sa.create_engine(
        "postgresql+psycopg://nobody@127.0.0.1:1/none", poolclass=sa.pool.NullPool
    )
    left: list[int] = []

    def connect() -> Engine:
        if not left:
            return postgres_engine
        left[0] -= 1
        return postgres_engine if left[0] > 0 else unreachable

    site = build_site(postgres_engine, connect)
    left.append(working + 1)
    during = site.request("GET", path)
    left.clear()
    after = site.request("GET", "/repositories")

    assert (during.status_code, during.headers.get("location")) == (503, None)
    assert "set-cookie" not in during.headers
    assert after.status_code == 200
