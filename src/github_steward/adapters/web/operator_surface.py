"""Authenticated server-rendered routes for local operator read models."""

from __future__ import annotations

from asyncio import to_thread
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape
from starlette.convertors import IntegerConvertor, register_url_convertor
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from github_steward.adapters.web.browser_security import (
    SESSION_COOKIE,
    MalformedCookies,
    one_cookie,
    secure_response,
)
from github_steward.adapters.web.protected_forms import (
    InvalidProtectedForm,
    csrf_form_view,
    protected_form,
)
from github_steward.application.operator_sessions import (
    AuthenticatedOperatorSession,
    OperatorSessionAuthenticator,
    OperatorSessionError,
    OperatorSessionMaintenanceService,
)
from github_steward.application.operator_surface import OperatorSurfaceService
from github_steward.application.protected_posts import (
    CsrfFormView,
    ManualRefreshService,
    ProtectedPostError,
    ProtectedPostFailure,
)
from github_steward.application.session_security import BrowserSecret

PAGE_SIZE_DEFAULT = 50
PAGE_SIZE_MAX = 100


class _PathNumberConvertor(IntegerConvertor):
    """A path number short enough for PostgreSQL bigint; longer ones do not match.

    Starlette's own ``int`` is unbounded, and Python refuses to parse more than
    4,300 digits, which turned such a path into a 500 before any login check.
    """

    regex = "[0-9]{1,18}"


register_url_convertor("path_number", _PathNumberConvertor())


def jinja_environment() -> Environment:
    return Environment(
        loader=FileSystemLoader(Path(__file__).with_name("templates")),
        autoescape=select_autoescape(enabled_extensions=("html",), default=True),
        undefined=StrictUndefined,
    )


class OperatorSurfaceRoutes:
    def __init__(
        self,
        *,
        service: OperatorSurfaceService,
        authenticator: OperatorSessionAuthenticator,
        maintenance: OperatorSessionMaintenanceService | None = None,
        environment: Environment | None = None,
        manual_refresh: ManualRefreshService | None = None,
        public_origin: str = "",
    ) -> None:
        self._service = service
        self._authenticator = authenticator
        self._maintenance = maintenance
        self._templates = environment or jinja_environment()
        self._manual_refresh = manual_refresh
        self._public_origin = public_origin

    async def refresh(self, request: Request) -> Response:
        try:
            form = await protected_form(request, self._public_origin)
            if self._manual_refresh is None:
                return secure_response(Response(status_code=503))
            repository_id = int(request.path_params["repository_id"])
            pull_number = request.path_params.get("pull_number")
            await to_thread(
                self._manual_refresh.refresh, form.proof, repository_id, pull_number
            )
            path = f"/repositories/{repository_id}"
            if pull_number is not None:
                path += f"/pulls/{pull_number}"
            return secure_response(RedirectResponse(path, status_code=303))
        except InvalidProtectedForm:
            return secure_response(Response(status_code=403))
        except ProtectedPostError as exc:
            if exc.outcome is ProtectedPostFailure.RESOURCE_NOT_FOUND:
                return self._not_found()
            status = {
                ProtectedPostFailure.INVALID_SESSION: 401,
                ProtectedPostFailure.INVALID_CSRF: 403,
                ProtectedPostFailure.PERSISTENCE_FAILED: 503,
            }[exc.outcome]
            return secure_response(Response(status_code=status))

    async def repositories(self, request: Request) -> Response:
        protected = await self._protected(request)
        if isinstance(protected, Response):
            return protected
        _, csrf = protected
        try:
            repositories = await to_thread(self._service.repositories)
            return self._render(
                "repositories.html", csrf=csrf, repositories=repositories
            )
        except Exception:
            return secure_response(Response(status_code=503))

    async def repository(self, request: Request) -> Response:
        protected = await self._protected(request)
        if isinstance(protected, Response):
            return protected
        _, csrf = protected
        repository_id = int(request.path_params["repository_id"])
        try:
            repository = await to_thread(self._service.repository, repository_id)
            if repository is None:
                return self._not_found()
            return self._render(
                "repository.html",
                csrf=csrf,
                repository=repository,
                pull_page=None,
            )
        except (ValueError, RuntimeError):
            return self._not_found()
        except Exception:
            return secure_response(Response(status_code=503))

    async def pulls(self, request: Request) -> Response:
        protected = await self._protected(request)
        if isinstance(protected, Response):
            return protected
        _, csrf = protected
        try:
            page, page_size = _pagination(request)
            repository_id = int(request.path_params["repository_id"])
            pull_page = await to_thread(
                self._service.pulls,
                repository_id,
                page=page,
                page_size=page_size,
            )
            if pull_page is None:
                return self._not_found()
            return self._render(
                "repository.html",
                csrf=csrf,
                repository=pull_page.repository,
                pull_page=pull_page,
            )
        except ValueError:
            return secure_response(Response(status_code=400))
        except RuntimeError:
            return self._not_found()
        except Exception:
            return secure_response(Response(status_code=503))

    async def pull(self, request: Request) -> Response:
        protected = await self._protected(request)
        if isinstance(protected, Response):
            return protected
        _, csrf = protected
        try:
            repository_id = int(request.path_params["repository_id"])
            pull_number = int(request.path_params["pull_number"])
            result = await to_thread(self._service.pull, repository_id, pull_number)
            if result is None:
                return self._not_found()
            repository, pull = result
            return self._render(
                "pull_request.html",
                csrf=csrf,
                repository=repository,
                pull=pull,
            )
        except (ValueError, RuntimeError):
            return self._not_found()
        except Exception:
            return secure_response(Response(status_code=503))

    async def _protected(
        self, request: Request
    ) -> tuple[AuthenticatedOperatorSession, CsrfFormView] | Response:
        try:
            return await self._session(request)
        except OperatorSessionError:
            return secure_response(Response(status_code=503))

    async def _session(
        self, request: Request
    ) -> tuple[AuthenticatedOperatorSession, CsrfFormView] | Response:
        try:
            raw = one_cookie(request, SESSION_COOKIE, required=True)
            assert raw is not None
            authenticated = await to_thread(
                self._authenticator.authenticate, BrowserSecret(raw)
            )
        except (MalformedCookies, ValueError):
            authenticated = None
        if authenticated is None:
            return secure_response(RedirectResponse("/login", status_code=303))
        csrf = await csrf_form_view(request, self._authenticator)
        if csrf is None:
            return secure_response(Response(status_code=403))
        if self._maintenance is not None:
            maintained = await to_thread(self._maintenance.maintain, authenticated)
            if maintained is None:
                return secure_response(Response(status_code=401))
            authenticated = maintained
        return authenticated, csrf

    def _render(self, template: str, **context: object) -> Response:
        context["refresh_enabled"] = self._manual_refresh is not None
        rendered = self._templates.get_template(template).render(**context)
        return secure_response(HTMLResponse(rendered))

    @staticmethod
    def _not_found() -> Response:
        return secure_response(HTMLResponse("Not found", status_code=404))


def operator_surface_routes(routes: OperatorSurfaceRoutes) -> list[Route]:
    return [
        Route(
            "/repositories/{repository_id:path_number}/refresh",
            routes.refresh,
            methods=["POST"],
        ),
        Route(
            "/repositories/{repository_id:path_number}/pulls/{pull_number:path_number}/refresh",
            routes.refresh,
            methods=["POST"],
        ),
        Route("/repositories", routes.repositories, methods=["GET"]),
        Route(
            "/repositories/{repository_id:path_number}",
            routes.repository,
            methods=["GET"],
        ),
        Route(
            "/repositories/{repository_id:path_number}/pulls",
            routes.pulls,
            methods=["GET"],
        ),
        Route(
            "/repositories/{repository_id:path_number}/pulls/{pull_number:path_number}",
            routes.pull,
            methods=["GET"],
        ),
    ]


def _pagination(request: Request) -> tuple[int, int]:
    def one_positive(name: str, default: int, maximum: int) -> int:
        values = request.query_params.getlist(name)
        if not values:
            return default
        if len(values) != 1 or not values[0].isascii() or not values[0].isdigit():
            raise ValueError("invalid pagination")
        value = int(values[0])
        if not 1 <= value <= maximum:
            raise ValueError("pagination outside bound")
        return value

    return (
        one_positive("page", 1, 10_001),
        one_positive("page_size", PAGE_SIZE_DEFAULT, PAGE_SIZE_MAX),
    )
