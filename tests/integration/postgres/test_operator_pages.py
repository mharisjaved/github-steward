"""Operator pages on a real database: another time zone, and an outage at any moment."""

import re
from collections.abc import Iterator
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from tests.operator_site import NOW, PULL, add_assessment, build_site, in_zone, tables

from github_steward.adapters.postgres.unit_of_work import PostgresUnitOfWork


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


def test_a_refresh_that_failed_for_good_is_shown_until_the_next_one(
    postgres_engine: Engine,
) -> None:
    site = build_site(postgres_engine)
    path = f"/repositories/{site.repository_id}/pulls/{PULL}"

    def shown() -> str:
        page = site.request("GET", path)
        assert page.status_code == 200
        (state,) = re.findall(r"<dd>REFRESH_(\w+)</dd>", page.text)
        return str(state)

    def finish(*, failed: bool) -> None:
        with PostgresUnitOfWork(postgres_engine) as unit:
            work = unit.refresh_scheduler.claim_next(
                owner="worker", now=NOW, lease_seconds=60
            )
            assert work is not None
            assert work.identity.repository_id == site.repository_id
            end = (
                unit.refresh_scheduler.complete_terminal
                if failed
                else unit.refresh_scheduler.complete_success
            )
            assert end(work=work, now=NOW)
            unit.commit()

    states = [shown()]
    for failed in (True, False):
        assert site.post_form(f"{path}/refresh").status_code == 303
        states.append(shown())
        finish(failed=failed)
        states.append(shown())
    assert states == ["NONE", "PENDING", "FAILED", "PENDING", "NONE"]


@pytest.mark.parametrize("reasons", [{"damaged": True}, [1], None])
def test_a_damaged_assessment_is_an_error_and_not_missing(
    postgres_engine: Engine, reasons: object
) -> None:
    site = build_site(postgres_engine)
    add_assessment(postgres_engine, site, {"reason_codes": reasons})
    pulls = f"/repositories/{site.repository_id}/pulls"
    answers = [
        site.request("GET", path).status_code
        for path in (pulls, f"{pulls}/{PULL}", f"{pulls}/{PULL + 1}")
    ]
    assert answers == [503, 503, 404]


def test_number_zero_is_not_found(postgres_engine: Engine) -> None:
    site = build_site(postgres_engine)
    repository = f"/repositories/{site.repository_id}"
    for path in ("/repositories/0", "/repositories/00/pulls", f"{repository}/pulls/0"):
        assert site.request("GET", path).status_code == 404
    assert (
        site.request("GET", f"/repositories/0{site.repository_id}").status_code == 200
    )
