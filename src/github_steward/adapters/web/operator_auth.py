"""Route-local browser OAuth and operator-session composition."""

from __future__ import annotations

import hmac
from asyncio import to_thread
from typing import Final
from urllib.parse import urlencode

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from github_steward.adapters.web.browser_security import (
    CSRF_COOKIE,
    OAUTH_PKCE_COOKIE,
    OAUTH_STATE_COOKIE,
    SESSION_COOKIE,
    MalformedCallback,
    MalformedCookies,
    OperatorWebConfiguration,
    clear_oauth_cookies,
    clear_session_cookies,
    one_cookie,
    secure_response,
    set_host_cookie,
    strict_callback_query,
)
from github_steward.adapters.web.github_webhook import (
    GitHubWebhookIngress,
    github_webhook_route,
)
from github_steward.adapters.web.operator_surface import (
    OperatorSurfaceRoutes,
    operator_surface_routes,
)
from github_steward.adapters.web.protected_forms import (
    InvalidProtectedForm,
    protected_form,
)
from github_steward.application.oauth_login import OAuthLoginService
from github_steward.application.operator_sessions import (
    NewOperatorSession,
    OperatorLoginService,
    OperatorSessionAuthenticator,
    OperatorSessionError,
    OperatorSessionFailure,
    OperatorSessionMaintenanceService,
)
from github_steward.application.operator_surface import OperatorSurfaceService
from github_steward.application.protected_posts import (
    ManualRefreshService,
    ProtectedOperatorPosts,
    ProtectedPostError,
    ProtectedPostFailure,
)
from github_steward.application.session_security import BrowserSecret
from github_steward.domain.webhook import DEFAULT_MAX_BODY_BYTES
from github_steward.ports.github_oauth import OAuthError, OAuthFailure, OAuthSecret

AUTHORIZE_ENDPOINT: Final = "https://github.com/login/oauth/authorize"


class OperatorBrowserRoutes:
    def __init__(
        self,
        *,
        configuration: OperatorWebConfiguration,
        oauth_login: OAuthLoginService,
        operator_login: OperatorLoginService,
        authenticator: OperatorSessionAuthenticator,
        protected_posts: ProtectedOperatorPosts | None = None,
        session_maintenance: OperatorSessionMaintenanceService | None = None,
    ) -> None:
        self._configuration = configuration
        self._oauth_login = oauth_login
        self._operator_login = operator_login
        self._authenticator = authenticator
        self._protected_posts = protected_posts
        self._session_maintenance = session_maintenance

    async def logout(self, request: Request) -> Response:
        try:
            form = await protected_form(request, self._configuration.public_origin)
            if self._protected_posts is None:
                return secure_response(Response(status_code=503))
            await to_thread(self._protected_posts.logout, form.proof)
        except InvalidProtectedForm:
            return secure_response(Response(status_code=403))
        except ProtectedPostError as exc:
            if exc.outcome is ProtectedPostFailure.INVALID_SESSION:
                return clear_session_cookies(secure_response(Response(status_code=401)))
            status = 403 if exc.outcome is ProtectedPostFailure.INVALID_CSRF else 503
            # On audit/storage failure retain both cookies: the revoke rolled back.
            return secure_response(Response(status_code=status))
        # A redirect replaces the page; after a 204 the browser keeps showing its data.
        return clear_session_cookies(
            secure_response(RedirectResponse("/login", status_code=303))
        )

    async def login(self, request: Request) -> Response:
        del request
        return secure_response(
            HTMLResponse(
                '<!doctype html><html><body><a href="/auth/github/start">'
                "Sign in with GitHub</a></body></html>"
            )
        )

    async def root(self, request: Request) -> Response:
        try:
            raw = one_cookie(request, SESSION_COOKIE, required=False)
            authenticated = (
                await to_thread(self._authenticator.authenticate, BrowserSecret(raw))
                if raw is not None
                else None
            )
        except (ValueError, MalformedCookies):
            authenticated = None
        except OperatorSessionError:
            return secure_response(Response(status_code=503))
        target = "/repositories" if authenticated is not None else "/login"
        return secure_response(RedirectResponse(target, status_code=303))

    async def start(self, request: Request) -> Response:
        del request
        try:
            started = await to_thread(self._oauth_login.start)
        except OAuthError as exc:
            status = 429 if exc.outcome is OAuthFailure.CAPACITY_EXHAUSTED else 503
            return secure_response(Response(status_code=status))
        query = urlencode(
            {
                "client_id": self._configuration.github_oauth_client_id,
                "redirect_uri": self._configuration.oauth_callback_url,
                "state": started.state.reveal(),
                "code_challenge": started.challenge,
                "code_challenge_method": "S256",
                "allow_signup": "false",
            }
        )
        response = secure_response(
            RedirectResponse(f"{AUTHORIZE_ENDPOINT}?{query}", status_code=303)
        )
        age = self._configuration.oauth_cookie_max_age_seconds
        set_host_cookie(
            response, OAUTH_STATE_COOKIE, started.state.reveal(), max_age=age
        )
        set_host_cookie(
            response, OAUTH_PKCE_COOKIE, started.verifier.reveal(), max_age=age
        )
        return response

    async def callback(self, request: Request) -> Response:
        try:
            code, callback_state = strict_callback_query(
                request.scope, self._configuration.callback_limits
            )
            cookie_state = one_cookie(request, OAUTH_STATE_COOKIE, required=True)
            verifier = one_cookie(request, OAUTH_PKCE_COOKIE, required=True)
            presented_session = one_cookie(request, SESSION_COOKIE, required=False)
            assert cookie_state is not None and verifier is not None
            if not hmac.compare_digest(callback_state, cookie_state):
                raise MalformedCallback
        except (MalformedCallback, MalformedCookies, ValueError):
            return clear_oauth_cookies(secure_response(Response(status_code=400)))

        try:
            created = await to_thread(
                self._complete_callback,
                callback_state,
                verifier,
                code,
                presented_session,
            )
        except OAuthError:
            return clear_oauth_cookies(secure_response(Response(status_code=503)))
        except OperatorSessionError as exc:
            status = (
                403 if exc.outcome is OperatorSessionFailure.NOT_AUTHORIZED else 503
            )
            return clear_oauth_cookies(secure_response(Response(status_code=status)))
        response = secure_response(RedirectResponse("/repositories", status_code=303))
        set_host_cookie(
            response,
            SESSION_COOKIE,
            created.session_token.reveal(),
            max_age=self._configuration.session.absolute_lifetime_seconds,
        )
        set_host_cookie(
            response,
            CSRF_COOKIE,
            created.csrf_token.reveal(),
            max_age=self._configuration.session.absolute_lifetime_seconds,
        )
        return clear_oauth_cookies(response)

    def _complete_callback(
        self,
        callback_state: str,
        verifier: str,
        code: str,
        presented_session: str | None,
    ) -> NewOperatorSession:
        """Keep consume/exchange/login ordered within one synchronous offload."""

        identity = self._oauth_login.resolve_callback(
            state=OAuthSecret(callback_state),
            verifier=OAuthSecret(verifier),
            code=OAuthSecret(code),
        )
        created = self._operator_login.login(
            identity,
            presented_session_token=(
                BrowserSecret(presented_session)
                if presented_session is not None
                else None
            ),
        )
        if self._session_maintenance is not None:
            # Bounded, in its own transaction, and never raises: it cannot undo
            # the login that has just been committed.
            self._session_maintenance.cleanup()
        return created


def create_operator_web_app(
    *,
    configuration: OperatorWebConfiguration,
    oauth_login: OAuthLoginService,
    operator_login: OperatorLoginService,
    authenticator: OperatorSessionAuthenticator,
    protected_posts: ProtectedOperatorPosts | None = None,
    operator_surface: OperatorSurfaceService | None = None,
    manual_refresh: ManualRefreshService | None = None,
    session_maintenance: OperatorSessionMaintenanceService | None = None,
    webhook_secret: bytes | None = None,
    webhook_ingress: GitHubWebhookIngress | None = None,
    webhook_max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
) -> Starlette:
    """Compose browser routes and, when supplied, the isolated webhook route.

    Nothing in this package starts a server yet. Whatever does must:

    - keep query strings out of access logs, in the server and in any proxy.
      Uvicorn logs them by default, and the query of /auth/github/callback holds
      the login code and state. Pass ``access_log=False`` or redact that route.
    - serve ``public_origin`` over HTTPS. The ``__Host-`` cookies require it.
    - pass ``session_maintenance``. Without it old sessions are never deleted and
      an active session is not extended.
    - if reachable from the internet, limit requests per client address to
      /auth/github/start in the proxy. The application cannot do this itself,
      because behind a proxy it sees only the proxy's address.
    """

    browser = OperatorBrowserRoutes(
        configuration=configuration,
        oauth_login=oauth_login,
        operator_login=operator_login,
        authenticator=authenticator,
        protected_posts=protected_posts,
        session_maintenance=session_maintenance,
    )
    routes = [
        Route("/", browser.root, methods=["GET"], name="operator-root"),
        Route("/login", browser.login, methods=["GET"], name="operator-login"),
        Route("/logout", browser.logout, methods=["POST"], name="operator-logout"),
        Route(
            "/auth/github/start",
            browser.start,
            methods=["GET"],
            name="github-oauth-start",
        ),
        Route(
            "/auth/github/callback",
            browser.callback,
            methods=["GET"],
            name="github-oauth-callback",
        ),
    ]
    if operator_surface is not None:
        routes.extend(
            operator_surface_routes(
                OperatorSurfaceRoutes(
                    service=operator_surface,
                    authenticator=authenticator,
                    maintenance=session_maintenance,
                    manual_refresh=manual_refresh,
                    public_origin=configuration.public_origin,
                )
            )
        )
    if (webhook_secret is None) != (webhook_ingress is None):
        raise ValueError("webhook composition requires both secret and ingress")
    if webhook_secret is not None and webhook_ingress is not None:
        routes.append(
            github_webhook_route(
                secret=webhook_secret,
                ingress=webhook_ingress,
                max_body_bytes=webhook_max_body_bytes,
            )
        )
    return Starlette(routes=routes)
