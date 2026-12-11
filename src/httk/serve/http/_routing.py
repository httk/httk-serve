"""Private routing guards shared by the httk-serve application constructors."""

import re
from collections.abc import Callable, Sequence
from typing import Any

from starlette.applications import Starlette
from starlette.responses import PlainTextResponse, Response
from starlette.routing import BaseRoute, Match, Mount, Router
from starlette.types import ASGIApp, Receive, Scope, Send

_CONTROL_CHARACTER = re.compile(r"[\x00-\x1f\x7f]")
"""A C0 control character (U+0000 to U+001F) or DEL (U+007F)."""


class _RejectControlCharacters:
    """Answer a fixed plain ``404`` for an HTTP path holding a C0 control character or DEL.

    A raw ``query_string`` that is not valid UTF-8 answers a fixed plain
    ``400``: Starlette's ``Request.url`` and ``query_params`` decode it
    strictly, and a server such as uvicorn's httptools parser passes such
    bytes through.

    Starlette route patterns end in ``$``, which also matches before a final
    newline, so a decoded path such as ``/item%0A`` could otherwise reach a
    route under a name that is not the route's. The check covers the decoded
    ``path`` and ``root_path`` of every ``http`` scope before routing; the
    response carries no request value.

    A composing application passes its ``router`` and a ``delegate`` predicate:
    a path whose first full match is a :class:`~starlette.routing.Mount` of an
    application the predicate accepts, one that applies this guard itself, is
    passed on, so that application answers in its own error style. An
    application with its own error documents passes ``respond``.

    :param app: Downstream ASGI application.
    :param router: The router whose mounts may answer for themselves.
    :param delegate: Whether a mounted application applies the guard itself.
    :param respond: Builds the fixed ``404`` or ``400`` response for a
        rejected scope; the default is plain text.
    """

    def __init__(
        self,
        app: ASGIApp,
        router: Router | None = None,
        delegate: Callable[[ASGIApp], bool] | None = None,
        respond: Callable[[Scope, int], Response] | None = None,
    ) -> None:
        self.app = app
        self.router = router
        self.delegate = delegate
        self.respond = respond or _plain_rejection

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        status = _rejected_status(scope) if scope["type"] == "http" else None
        if status is not None:
            delegated = self._delegated_scope(scope)
            if delegated is None:
                await self.respond(scope, status)(scope, receive, send)
                return
            await self.app(delegated, receive, send)
            return
        await self.app(scope, receive, send)

    def _delegated_scope(self, scope: Scope) -> Scope | None:
        """Return the scope to forward when a self-guarded mount owns ``scope``, else ``None``."""
        if self.router is None or self.delegate is None:
            return None
        path = scope.get("path", "")
        root_path = scope.get("root_path", "")
        if not isinstance(path, str) or not isinstance(root_path, str):
            return None
        # Starlette's Mount pattern uses '.*' without DOTALL, so replace '\n' with '\x00'
        # so both route matching and Router dispatch reach the self-guarded child mount.
        probe_scope = {**scope, "path": path.replace("\n", "\x00")} if "\n" in path else scope
        for route in self.router.routes:
            match, _child_scope = route.matches(probe_scope)
            if match is Match.FULL:
                return probe_scope if isinstance(route, Mount) and self.delegate(route.app) else None
        return None


def _rejected_status(scope: Scope) -> int | None:
    """Return ``404`` for a malformed decoded path, ``400`` for a non-UTF-8 query, otherwise ``None``."""
    path = scope.get("path", "")
    root_path = scope.get("root_path", "")
    if (
        not isinstance(path, str)
        or not isinstance(root_path, str)
        or _CONTROL_CHARACTER.search(path)
        or _CONTROL_CHARACTER.search(root_path)
    ):
        return 404
    if not _is_utf8(scope.get("query_string", b"")):
        return 400
    return None


def _plain_rejection(_scope: Scope, status: int) -> Response:
    """Answer a rejected scope with fixed plain text."""
    return PlainTextResponse("Not Found" if status == 404 else "Bad Request", status_code=status)


def _is_utf8(query_string: object) -> bool:
    """Report whether a raw ``query_string`` is bytes holding valid UTF-8."""
    if not isinstance(query_string, bytes):
        return False
    try:
        query_string.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _applies_guard(app: object) -> bool:
    """Report whether an application was built with the shared control-character guard."""
    return isinstance(app, Starlette) and any(
        middleware.cls is _RejectControlCharacters for middleware in app.user_middleware
    )


def _guarded_starlette(
    *,
    routes: Sequence[BaseRoute],
    debug: bool = False,
    lifespan: Callable[[Starlette], Any] | None = None,
    delegate: Callable[[ASGIApp], bool] | None = None,
) -> Starlette:
    """Construct a Starlette application with the shared routing guards.

    Trailing-slash redirects are disabled, because Starlette builds their
    ``Location`` from the request's ``Host`` header, and the control-character
    guard is the first user middleware; middleware added later wraps it.

    :param routes: The application's routes.
    :param debug: Whether Starlette debug responses are enabled.
    :param lifespan: Optional Starlette lifespan callable.
    :param delegate: For a composing application, whether a mounted
        application applies the guard itself and may answer for its paths.
    :return: The guarded application.
    """
    app = Starlette(debug=debug, routes=routes, lifespan=lifespan)
    app.router.redirect_slashes = False
    app.add_middleware(_RejectControlCharacters, router=app.router, delegate=delegate)
    return app
