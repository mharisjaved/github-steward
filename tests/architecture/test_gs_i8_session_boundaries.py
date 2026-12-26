"""Static browser-session layering, composition, and deferred-scope contracts."""

import ast
from pathlib import Path

from github_steward.adapters.postgres.metadata import metadata

SRC = Path(__file__).parents[2] / "src" / "github_steward"
APPLICATION = {
    "application/operator_sessions.py",
    "application/session_security.py",
    "application/protected_posts.py",
    "application/operator_surface.py",
}


def imports(relative: str) -> set[str]:
    tree = ast.parse((SRC / relative).read_text())
    values = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }
    values.update(
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    )
    return values


def test_session_application_is_framework_and_transport_independent() -> None:
    for relative in APPLICATION:
        assert not any(
            name.startswith(
                (
                    "starlette",
                    "sqlalchemy",
                    "httpx",
                    "jinja2",
                    "github_steward.adapters",
                    "github_steward.infrastructure",
                )
            )
            for name in imports(relative)
        )


def test_domain_remains_free_of_web_persistence_and_template_technology() -> None:
    for path in (SRC / "domain").rglob("*.py"):
        tree = ast.parse(path.read_text())
        imported = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module is not None
        }
        imported.update(
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        )
        assert not {name.split(".")[0] for name in imported} & {
            "starlette",
            "sqlalchemy",
            "httpx",
            "jinja2",
        }


def test_web_adapter_composes_services_without_global_security_middleware() -> None:
    source = (SRC / "adapters/web/operator_auth.py").read_text()
    assert "OAuthLoginService" in source
    assert "OperatorLoginService" in source
    assert "OperatorSessionAuthenticator" in source
    assert "github_webhook_route" in source
    for prohibited in (
        "Middleware(",
        "BaseHTTPMiddleware",
        "request.body(",
        "request.form(",
        "CORSMiddleware",
    ):
        assert prohibited not in source


def test_raw_browser_credentials_have_no_persistence_columns() -> None:
    forbidden = {
        "session_token",
        "csrf_token",
        "oauth_state",
        "pkce_verifier",
        "authorization_code",
        "access_token",
        "refresh_token",
    }
    columns = {
        column.name for table in metadata.tables.values() for column in table.columns
    }
    assert not columns & forbidden
    assert {
        "session_token_digest",
        "csrf_token_digest",
        "state_digest",
        "pkce_verifier_digest",
    } <= columns


def test_read_only_operator_routes_have_no_acquisition_or_mutation_dependency() -> None:
    web = (SRC / "adapters/web/operator_surface.py").read_text()
    for route in (
        'Route("/repositories"',
        '"/repositories/{repository_id:path_number}"',
        '"/repositories/{repository_id:path_number}/pulls"',
        '"/repositories/{repository_id:path_number}/pulls/{pull_number:path_number}"',
    ):
        assert route in web
    for prohibited in (
        "OAuthLoginService",
        "CredentialBroker",
        "request_refresh",
        "github_steward.adapters.github",
        "github_steward.infrastructure",
    ):
        assert prohibited not in web

    application = (SRC / "application/operator_surface.py").read_text()
    assert "evaluate_freshness(" in application
    assert "timedelta" not in application
    postgres = (SRC / "adapters/postgres/operator_surface.py").read_text()
    assert 'capability == "AUTHORIZED_READ"' in postgres
    assert "write_enabled.is_(False)" in postgres
    webhook = (SRC / "adapters/web/github_webhook.py").read_text()
    assert "operator_surface" not in webhook and "jinja2" not in webhook.lower()


def test_protected_post_http_parser_is_route_local_and_webhook_independent() -> None:
    source = (SRC / "adapters/web/protected_forms.py").read_text()
    assert "request.stream()" in source
    assert "request.body(" not in source and "request.form(" not in source
    webhook = (SRC / "adapters/web/github_webhook.py").read_text()
    assert "protected_forms" not in webhook and "protected_posts" not in webhook
    assert "jinja2" not in webhook.lower()
    project = (SRC.parents[1] / "pyproject.toml").read_text()
    assert '"Jinja2>=3.1.6,<4"' in project
    for path in (SRC / "application").glob("*.py"):
        assert not any(
            name.split(".")[0] in {"starlette", "sqlalchemy", "jinja2"}
            for name in imports(path.relative_to(SRC).as_posix())
        )


def test_manual_refresh_composes_only_protected_post_and_scheduler_ports() -> None:
    source = (SRC / "application/protected_posts.py").read_text()
    for required in (
        "self._posts.execute(proof, schedule_and_audit)",
        "lock_repository_authorization(",
        "unit.refresh_scheduler.request_refresh(",
        "unit.operator_audits.append(",
        'entity_kind="github_pull_request"',
    ):
        assert required in source
    for forbidden in (
        "github_oauth",
        "OAuthSecret",
        "OpaqueBearerToken",
        "CredentialBroker",
        "MintReadToken",
        "ObserveAuthorization",
        "github_steward.adapters",
        "httpx",
    ):
        assert forbidden not in source
    web = (SRC / "adapters/web/operator_surface.py").read_text()
    assert "await protected_form(request, self._public_origin)" in web
    assert "csrf_proof(" not in web and "compare_digest(" not in web
    tree = ast.parse(web)
    cls = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "OperatorSurfaceRoutes"
    )
    for method in cls.body:
        if isinstance(method, ast.AsyncFunctionDef) and method.name in {
            "repositories",
            "repository",
            "pulls",
            "pull",
        }:
            assert "_manual_refresh" not in ast.unparse(method)


def test_session_authority_uses_numeric_id_and_current_version() -> None:
    source = (SRC / "application/operator_sessions.py").read_text()
    assert "identity.github_user_id" in source
    assert "session.authorization_version == authorization.version" in source
    assert "login_snapshot" not in source
    assert "revoke_all_active" not in source


def test_templates_keep_explicit_view_models_and_cannot_disable_escaping() -> None:
    from jinja2 import StrictUndefined, meta, nodes

    from github_steward.adapters.web.operator_surface import jinja_environment

    environment = jinja_environment()
    assert environment.undefined is StrictUndefined
    assert callable(environment.autoescape) and environment.autoescape("page.html")
    allowed = {
        "csrf",
        "repositories",
        "repository",
        "pull_page",
        "pull",
        "refresh_enabled",
    }
    for template in (SRC / "adapters/web/templates").glob("*.html"):
        tree = environment.parse(template.read_text())
        local_aliases = set()
        for assignment in tree.find_all(nodes.Assign):
            # Jinja's static metadata includes this conditional local alias.
            assert isinstance(assignment.target, nodes.Name)
            assert assignment.target.name == "assessment"
            value = assignment.node
            assert isinstance(value, nodes.Getattr) and value.attr == "assessment"
            assert isinstance(value.node, nodes.Getattr)
            assert value.node.attr == "assessment_history"
            assert isinstance(value.node.node, nodes.Name)
            assert value.node.node.name == "pull"
            local_aliases.add(assignment.target.name)
        assert meta.find_undeclared_variables(tree) <= allowed | local_aliases
        assert not list(tree.find_all(nodes.EvalContextModifier))
        assert all(node.name != "safe" for node in tree.find_all(nodes.Filter))
        assert all(
            not node.attr.startswith("_") for node in tree.find_all(nodes.Getattr)
        )
