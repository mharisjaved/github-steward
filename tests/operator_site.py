"""The whole operator web application on the test database, with one signed-in operator."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

import httpx
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from github_steward.adapters.github.oauth import (
    GitHubOAuthConfiguration,
    GitHubOAuthHttpAdapter,
)
from github_steward.adapters.postgres.metadata import metadata
from github_steward.adapters.postgres.operator_surface import (
    PostgresOperatorSurfaceReader,
)
from github_steward.adapters.postgres.unit_of_work import PostgresUnitOfWork
from github_steward.adapters.web import (
    OperatorWebConfiguration,
    create_operator_web_app,
)
from github_steward.application.oauth_login import OAuthLoginService
from github_steward.application.operator_admin import OperatorAdminService
from github_steward.application.operator_sessions import (
    OperatorLoginService,
    OperatorSessionAuthenticator,
    OperatorSessionMaintenanceService,
)
from github_steward.application.operator_surface import OperatorSurfaceService
from github_steward.application.protected_posts import (
    ManualRefreshService,
    ProtectedOperatorPosts,
)
from github_steward.ports.github_oauth import OAuthSecret, VerifiedGitHubUserIdentity

ORIGIN = "https://operator.example"
NOW = datetime(2026, 9, 20, 12, tzinfo=UTC)
HEAD = "a" * 40
PULL = 17
tables = SimpleNamespace(**metadata.tables)


class Clock:
    def now(self) -> datetime:
        return NOW


@dataclass
class Site:
    """The whole web application on the real test database, with one operator."""

    app: Any
    repository_id: int
    repository_name: str
    cookies: dict[str, str] = field(default_factory=dict)

    @property
    def csrf(self) -> str:
        return next(v for k, v in self.cookies.items() if "csrf" in k)

    def request(
        self,
        method: str,
        path: str,
        *,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        client: str = "198.51.100.1",
        signed_in: bool = True,
    ) -> httpx.Response:
        sent = dict(headers or {})
        if signed_in and self.cookies:
            sent["cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())

        async def call() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.app, client=(client, 40000))
            async with httpx.AsyncClient(
                transport=transport, base_url=ORIGIN, follow_redirects=False
            ) as browser:
                return await browser.request(method, path, content=body, headers=sent)

        return asyncio.run(call())

    def post_form(self, path: str) -> httpx.Response:
        return self.request(
            "POST",
            path,
            body=urlencode({"csrf_token": self.csrf}).encode(),
            headers={
                "content-type": "application/x-www-form-urlencoded",
                "origin": ORIGIN,
            },
        )


def build_site(engine: Engine, connect: Callable[[], Engine] | None = None) -> Site:
    """`connect` lets a test replace the database that the web application uses."""

    clock = Clock()
    current = connect or (lambda: engine)

    def unit() -> PostgresUnitOfWork:
        return PostgresUnitOfWork(current())

    class Reader:
        def __getattr__(self, name: str) -> Any:
            return getattr(PostgresOperatorSurfaceReader(current()), name)

    repository_id = uuid4().int % 10**12 + 1
    repository_name = f"private-repository-{repository_id}"
    observation, version = uuid4(), uuid4()
    with engine.begin() as connection:
        connection.execute(
            tables.installation_observation.insert().values(
                observation_id=observation,
                installation_id=7001,
                app_id=8001,
                account_id=9001,
                account_type="Organization",
                repository_selection="selected",
                permission_metadata="read",
                permission_pull_requests="read",
                permission_checks="read",
                permission_statuses="read",
                suspended=False,
                observed_at=NOW,
                source_digest="1" * 64,
            )
        )
        connection.execute(
            tables.repository_authorization.insert().values(
                repository_id=repository_id,
                authorization_version=1,
                installation_id=7001,
                installation_observation_id=observation,
                route_owner="local-owner",
                route_repository=repository_name,
                installation_account_id=9001,
                repository_selected=True,
                route_verified=True,
                granted_metadata="read",
                granted_pull_requests="read",
                granted_checks="read",
                granted_statuses="read",
                capability="AUTHORIZED_READ",
                write_enabled=False,
                updated_at=NOW,
            )
        )
        connection.execute(
            tables.canonical_observation.insert().values(
                observation_version_id=version,
                entity_kind="github_pull_request",
                entity_id=f"{repository_id}:{PULL}",
                schema_id="github-steward/coherent-analysis-view/v1",
                schema_version=1,
                observed_at=NOW,
                canonical_payload={
                    "anchor": {
                        "repository_id": repository_id,
                        "pull_number": PULL,
                        "head_sha": HEAD,
                        "state": "open",
                    }
                },
                digest_format="jcs-sha256/v1",
                digest_value="2" * 64,
            )
        )
        connection.execute(
            tables.current_observation_pointer.insert().values(
                entity_kind="github_pull_request",
                entity_id=f"{repository_id}:{PULL}",
                observation_version_id=version,
                ordering_key={"sealed": NOW.isoformat()},
                pointer_version=0,
                updated_at=NOW,
            )
        )
    callback = f"{ORIGIN}/auth/github/callback"
    github = GitHubOAuthConfiguration(
        "synthetic-client-id", OAuthSecret("synthetic-client-secret"), callback
    )
    operator_id = uuid4().int % 10**12 + 1
    OperatorAdminService(unit_of_work_factory=unit, clock=clock).grant(operator_id)
    login = OperatorLoginService(unit_of_work_factory=unit, clock=clock)
    app = create_operator_web_app(
        configuration=OperatorWebConfiguration(
            public_origin=ORIGIN, oauth_callback_url=callback, github_oauth=github
        ),
        oauth_login=OAuthLoginService(
            unit_of_work_factory=unit,
            clock=clock,
            transport=GitHubOAuthHttpAdapter(github),
        ),
        operator_login=login,
        authenticator=OperatorSessionAuthenticator(
            unit_of_work_factory=unit, clock=clock
        ),
        protected_posts=ProtectedOperatorPosts(unit_of_work_factory=unit, clock=clock),
        operator_surface=OperatorSurfaceService(reader=Reader(), clock=clock),
        manual_refresh=ManualRefreshService(unit_of_work_factory=unit, clock=clock),
        session_maintenance=OperatorSessionMaintenanceService(
            unit_of_work_factory=unit, clock=clock
        ),
    )
    created = login.login(VerifiedGitHubUserIdentity(operator_id, "synthetic-login"))
    return Site(
        app,
        repository_id,
        repository_name,
        {
            "__Host-gs-session": created.session_token.reveal(),
            "__Host-gs-csrf": created.csrf_token.reveal(),
        },
    )


def in_zone(engine: Engine, zone: str) -> Engine:
    """The same database, for a server whose time zone setting is `zone`."""

    return sa.create_engine(
        engine.url,
        connect_args={"options": f"-c timezone={zone}"},
        poolclass=sa.pool.NullPool,
    )


def add_assessment(engine: Engine, site: Site, payload: dict[str, object]) -> None:
    profile, view = uuid4(), uuid4()
    with engine.begin() as connection:
        connection.execute(
            tables.preparedness_profile.insert().values(
                profile_id=profile,
                profile_version=1,
                repository_id=site.repository_id,
                effective_from=NOW,
                schema_id="github-steward/preparedness-profile/v1",
                canonical_payload={"profile": "local"},
                digest_format="jcs-sha256/v1",
                digest_value="3" * 64,
            )
        )
        connection.execute(
            tables.analysis_view.insert().values(
                analysis_view_id=view,
                schema_id="github-steward/coherent-analysis-view/v1",
                schema_version=1,
                canonical_payload={"facets": {"check_runs": []}},
                digest_format="jcs-sha256/v1",
                digest_value="4" * 64,
            )
        )
        connection.execute(
            tables.preparedness_assessment.insert().values(
                assessment_id=uuid4(),
                repository_id=site.repository_id,
                pull_number=PULL,
                head_sha=HEAD,
                profile_id=profile,
                profile_version=1,
                profile_digest_format="jcs-sha256/v1",
                profile_digest_value="3" * 64,
                analysis_view_id=view,
                analysis_view_digest_format="jcs-sha256/v1",
                analysis_view_digest_value="4" * 64,
                evidence_sealed_at=NOW,
                evaluated_at=NOW,
                verdict="INDETERMINATE",
                schema_id="github-steward/preparedness-assessment/v1",
                canonical_payload=payload,
                digest_format="jcs-sha256/v1",
                digest_value="5" * 64,
            )
        )
