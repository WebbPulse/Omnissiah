"""The ASGI application `omnissiah ui` serves: the config API, the session exchange and the UI.

`create_app` wires the routes in `api`, the checks in `security` and the prebuilt frontend
bundle into one FastAPI application. The bundle is optional: without it the root page says
the UI was not built, and the API still answers.
"""

import json
from collections.abc import Awaitable, Callable
from pathlib import Path, PurePosixPath
from typing import Final

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.types import Scope

from omnissiah.core.manifest import ManifestError
from omnissiah.local.chat import ChatError, ChatService
from omnissiah.local.config import ConfigError
from omnissiah.local.config_service import ConfigWriteError, LocalConfigService
from omnissiah.local.control import UnknownScopeError, UnknownSmeError
from omnissiah.local.http.api import Problem, build_router
from omnissiah.local.http.security import (
    API_PREFIX,
    SESSION_NEXT,
    SESSION_PATH,
    SESSION_QUERY,
    SessionGuard,
    is_api_path,
    new_token,
    safe_next,
)

BUNDLE_DIRECTORY: Final = Path(__file__).resolve().parent.parent / "ui_static"
NOT_BUILT_PAGE: Final = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Omnissiah</title></head>
<body>
<h1>Omnissiah</h1>
<p>The UI was not built. From a source checkout, restart <code>uv run omnissiah ui</code>
without <code>--no-build</code> and it builds the UI first. The API under <code>/api</code>
works without it.</p>
</body>
</html>
"""
INVALID_LINK_PAGE: Final = (
    "This link has no valid session token. Open the URL `omnissiah ui` printed, "
    "or restart it for a new one."
)
PROBLEM_JSON: Final = "application/problem+json"
HTML_TYPE: Final = "text/html"
NO_FALLBACK: Final = frozenset({"assets", "api"})
type CallNext = Callable[[Request], Awaitable[Response]]


def _problem(status_code: int, detail: str, problems: tuple[str, ...] = ()) -> JSONResponse:
    """Render a failure as a `Problem` body.

    Args:
        status_code: The HTTP status.
        detail: One line on what went wrong.
        problems: Every specific problem found.

    Returns:
        The response.
    """
    body = Problem(detail=detail, problems=problems)
    return JSONResponse(body.model_dump(mode="json"), status_code=status_code)


def _install_error_handlers(app: FastAPI) -> None:
    """Answer every failure the service raises as a `Problem`.

    Args:
        app: The application.
    """

    async def write_refused(_: Request, error: Exception) -> Response:
        """Answer a refused config write with 422 and its problems."""
        problems = error.problems if isinstance(error, ConfigWriteError) else ()
        return _problem(status.HTTP_422_UNPROCESSABLE_CONTENT, "the write was refused", problems)

    async def config_invalid(_: Request, error: Exception) -> Response:
        """Answer an invalid config or manifest with 500 and its problems."""
        problems = error.problems if isinstance(error, ConfigError | ManifestError) else ()
        return _problem(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "the config or manifest is invalid", problems
        )

    async def not_found(_: Request, error: Exception) -> Response:
        """Answer an unknown scope or SME with 404."""
        return _problem(status.HTTP_404_NOT_FOUND, str(error))

    async def invalid_request(_: Request, error: Exception) -> Response:
        """Answer a request that fails validation with 422 and each field's problem."""
        problems = (
            tuple(
                f"{'.'.join(str(part) for part in issue['loc'])}: {issue['msg']}"
                for issue in error.errors()
            )
            if isinstance(error, RequestValidationError)
            else ()
        )
        return _problem(status.HTTP_422_UNPROCESSABLE_CONTENT, "the request is invalid", problems)

    async def http_error(_: Request, error: Exception) -> Response:
        """Answer an HTTP error raised by a route or the router as a `Problem`."""
        if not isinstance(error, HTTPException):
            return _problem(status.HTTP_500_INTERNAL_SERVER_ERROR, "internal error")
        return _problem(error.status_code, str(error.detail))

    async def chat_refused(_: Request, error: Exception) -> Response:
        """Answer a refused chat request with its RFC 9457 problem."""
        if not isinstance(error, ChatError):
            return _problem(status.HTTP_500_INTERNAL_SERVER_ERROR, "internal error")
        return JSONResponse(
            error.problem.model_dump(mode="json"),
            status_code=error.problem.status,
            media_type=PROBLEM_JSON,
        )

    app.add_exception_handler(ChatError, chat_refused)
    app.add_exception_handler(ConfigWriteError, write_refused)
    app.add_exception_handler(ConfigError, config_invalid)
    app.add_exception_handler(ManifestError, config_invalid)
    app.add_exception_handler(UnknownScopeError, not_found)
    app.add_exception_handler(UnknownSmeError, not_found)
    app.add_exception_handler(RequestValidationError, invalid_request)
    app.add_exception_handler(HTTPException, http_error)


def _install_guard(app: FastAPI, guard: SessionGuard) -> None:
    """Refuse foreign hosts, cross-origin writes and API calls without a session.

    Args:
        app: The application.
        guard: The process's checks.
    """

    @app.middleware("http")
    async def check_request(request: Request, call_next: CallNext) -> Response:
        """Apply the Host, Origin and session checks before any route runs."""
        if not guard.host_allowed(request.headers.get("host")):
            return PlainTextResponse("host not allowed", status.HTTP_403_FORBIDDEN)
        if not guard.origin_allowed(request.method, request.headers.get("origin")):
            return PlainTextResponse("cross-origin write refused", status.HTTP_403_FORBIDDEN)
        if is_api_path(request.url.path) and not guard.token_matches(
            request.cookies.get(guard.cookie_name)
        ):
            return _problem(status.HTTP_401_UNAUTHORIZED, "no valid session")
        return await call_next(request)


def _install_session(app: FastAPI, guard: SessionGuard) -> None:
    """Add the route that exchanges the printed token for a session cookie.

    Args:
        app: The application.
        guard: The process's checks.
    """

    @app.get(SESSION_PATH, include_in_schema=False)
    async def start_session(request: Request) -> Response:
        """Exchange the printed token for a session cookie and go to the UI page it names."""
        if not guard.token_matches(request.query_params.get(SESSION_QUERY)):
            return PlainTextResponse(INVALID_LINK_PAGE, status.HTTP_401_UNAUTHORIZED)
        target = safe_next(request.query_params.get(SESSION_NEXT))
        response = RedirectResponse(target, status.HTTP_303_SEE_OTHER)
        response.set_cookie(
            guard.cookie_name, guard.token, path="/", httponly=True, samesite="strict"
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response


class _SinglePageFiles(StaticFiles):
    """Static files that answer an unknown page path with the app's index page.

    The UI's pages live at client-side paths such as `/scopes` or `/scopes/omni.core`, so a
    full page load of one must get the bundle's `index.html`. An extensionless path always
    does. A path whose last segment has a dot does only when the browser asks for HTML,
    so a missing script or stylesheet still 404s. Nothing under `/assets` or `/api` ever
    falls back.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        """Serve the file at a path, or the index page for a missing page path.

        Args:
            path: The requested path, relative to the bundle.
            scope: The ASGI request scope.

        Returns:
            The response.

        Raises:
            HTTPException: 404 for a missing path that is not a page.
        """
        try:
            return await super().get_response(path, scope)
        except HTTPException as error:
            if error.status_code != status.HTTP_404_NOT_FOUND or not _is_page(path, scope):
                raise
            return await super().get_response("index.html", scope)


def _is_page(path: str, scope: Scope) -> bool:
    """Whether a missing path is a UI page, to answer with the index page.

    Args:
        path: The requested path, relative to the bundle.
        scope: The ASGI request scope.

    Returns:
        False under `/assets` or `/api`; otherwise True for an extensionless path, and
        for any other path only when the request accepts HTML.
    """
    parts = PurePosixPath(path).parts
    if parts and parts[0] in NO_FALLBACK:
        return False
    if not PurePosixPath(path).suffix:
        return True
    return HTML_TYPE in Headers(scope=scope).get("accept", "")


def _install_bundle(app: FastAPI, bundle: Path) -> None:
    """Serve the prebuilt frontend, or a page saying it was not built.

    Args:
        app: The application.
        bundle: The directory holding the built frontend.
    """
    if (bundle / "index.html").is_file():
        app.mount("/", _SinglePageFiles(directory=bundle, html=True), name="ui")
        return

    @app.get("/", include_in_schema=False)
    async def not_built() -> HTMLResponse:
        """Say the UI was not built."""
        return HTMLResponse(NOT_BUILT_PAGE)


def create_app(
    service: LocalConfigService,
    *,
    token: str,
    port: int,
    bundle: Path = BUNDLE_DIRECTORY,
    chat: ChatService | None = None,
) -> FastAPI:
    """Build the application `omnissiah ui` serves.

    Args:
        service: The config service every API route calls.
        token: The per-process session token.
        port: The port the server listens on, which the Host and Origin checks expect.
        bundle: The directory holding the built frontend.
        chat: The chat the chat routes serve; one over `service` if omitted.

    Returns:
        The application.
    """
    guard = SessionGuard(token=token, port=port)
    app = FastAPI(
        title="Omnissiah local config API",
        version="1",
        openapi_url=f"{API_PREFIX}/openapi.json",
        docs_url=None,
        redoc_url=None,
    )
    _install_error_handlers(app)
    _install_guard(app, guard)
    _install_session(app, guard)
    app.include_router(build_router(service, chat), prefix=API_PREFIX)
    _install_bundle(app, bundle)
    return app


def openapi_json() -> str:
    """Render the API's OpenAPI document, which depends on no install, token or port.

    Returns:
        The document as indented JSON with a trailing newline, as the frontend commits it.
    """
    app = create_app(LocalConfigService(), token=new_token(), port=0)
    return json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n"
