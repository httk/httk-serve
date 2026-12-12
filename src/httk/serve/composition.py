"""Compose caller-owned Starlette applications at explicit URL paths."""

from collections.abc import Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import BaseRoute, Mount, Route
from starlette.types import Receive, Scope, Send

from .http._routing import _applies_guard, _guarded_starlette


def _validate_mount_path(path: object) -> str:
    """Validate and return a canonical absolute mount path."""
    if not isinstance(path, str) or not path:
        raise ValueError("mount paths must be non-empty strings")
    if path == "/":
        return path
    if (
        not path.startswith("/")
        or path.endswith("/")
        or "//" in path
        or "\\" in path
        or "?" in path
        or "#" in path
        or any(ord(character) < 32 or ord(character) == 127 for character in path)
    ):
        raise ValueError("mount paths must be canonical absolute paths")
    segments = path.split("/")
    if any(segment in ("", ".", "..") for segment in segments[1:]):
        raise ValueError("mount paths must be canonical absolute paths")
    return path


@dataclass(frozen=True, slots=True)
class ASGIAppMount:
    """Associate a Starlette application with an explicit absolute path.

    By default the application is mounted below ``path``: it serves every path
    under it, relative to ``path``. An exact mount instead routes only HTTP
    requests for ``path`` itself to the application, with every method, and
    leaves the scope's ``path`` and ``root_path`` unchanged, so the
    application serves ``path`` as its own route, as a document at a fixed URL
    such as a well-known URI does. A WebSocket connection never reaches an
    exact mount, and an exact mount takes no part in the composition's reverse
    routing (``url_path_for``).

    :param path: Canonical absolute URL path, with ``/`` reserved for a root
        fallback.
    :param app: Starlette application to mount.
    :param exact: Whether only ``path`` itself reaches the application.

    The composed application owns the mounted applications for the duration of
    its lifespan and enters each distinct child's Starlette lifespan once.
    Constructing a mount or a composition does not close or otherwise mutate
    caller-owned applications when validation fails.
    """

    path: str
    app: Starlette
    exact: bool = False

    def __post_init__(self) -> None:
        _validate_mount_path(self.path)
        if not isinstance(self.app, Starlette):
            raise TypeError("ASGIAppMount.app must be a Starlette application")
        if not isinstance(self.exact, bool):
            raise TypeError("ASGIAppMount.exact must be a bool")
        if self.exact and self.path == "/":
            raise ValueError("an exact mount needs a path other than '/'")


class _MountedChild:
    """Own one child's yielded lifespan state and route calls to that child."""

    def __init__(self, app: Starlette) -> None:
        self.app = app
        self.state: dict[str, Any] = {}

    @property
    def routes(self) -> list[BaseRoute]:
        """Return the live child route table for Starlette reverse routing."""
        return self.app.routes

    @asynccontextmanager
    async def lifespan(self):
        try:
            async with self.app.router.lifespan_context(self.app) as state:
                self.state = dict(state or {})
                yield
        finally:
            self.state.clear()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        child_scope = dict(scope)
        if scope["type"] in {"http", "websocket"}:
            child_scope["state"] = {**dict(scope.get("state") or {}), **self.state}
        await self.app(child_scope, receive, send)


def _ordered_mounts(mounts: Iterable[ASGIAppMount], root: ASGIAppMount | None) -> list[ASGIAppMount]:
    """Validate mount ownership and return routes from specific to broad."""
    supplied = list(mounts)
    if any(not isinstance(mount, ASGIAppMount) for mount in supplied):
        raise TypeError("mounts must contain ASGIAppMount instances")
    if root is not None and not isinstance(root, ASGIAppMount):
        raise TypeError("root must be an ASGIAppMount instance or None")

    paths = [mount.path for mount in supplied]
    if "/" in paths:
        raise ValueError("the root mount must be supplied with root=, not among mounts")
    if root is not None and root.path != "/":
        raise ValueError("root mount path must be '/'")
    if len(paths) != len(set(paths)):
        raise ValueError("mount paths must be unique")

    return sorted(supplied, key=lambda mount: (-mount.path.count("/"), mount.path))


def compose_asgi_apps(mounts: Iterable[ASGIAppMount], *, root: ASGIAppMount | None = None) -> Starlette:
    """Compose Starlette applications at caller-selected URL paths.

    More-specific paths are routed before their ancestors regardless of caller
    order. At application startup, each distinct mounted child is entered in
    that deterministic route order and is exited in reverse order; a failed
    startup unwinds children that already started. The returned parent owns
    lifespan coordination but not application configuration or data.

    A request matching no mount gets Starlette's plain-text ``404``. A request
    for a mount path without its trailing slash, with any method, is answered
    ``307`` with ``Location`` set to the mount path with a trailing slash under
    the deployment's ``root_path``. An exact mount's path instead reaches its
    application unchanged, with any method, and nothing below it does: its
    trailing-slash variant is not redirected. The target is a relative reference built only
    from the server's own configuration: it never derives from the request's
    ``Host`` (as Starlette's own slash redirects do), and the request's query
    is not carried over. A decoded path holding
    a C0 control character or DEL answers the plain ``404`` before routing,
    unless it routes below the prefix mount of a child built by an *httk-serve* constructor that
    applies the same guard, which then answers in its own error style; no
    other child ever sees such a path.

    :param mounts: Service mounts with paths other than ``/``.
    :param root: Optional ``ASGIAppMount`` at ``/`` used as the fallback route.
    :return: Parent Starlette application containing the requested mounts.
    :raises TypeError: If a descriptor or application has the wrong type.
    :raises ValueError: If paths are malformed, noncanonical, or duplicated.
    """
    ordered = _ordered_mounts(mounts, root)
    all_mounts = ordered + ([root] if root is not None else [])
    children_by_id: dict[int, _MountedChild] = {}
    children: list[_MountedChild] = []
    routes: list[BaseRoute] = []
    for mount in all_mounts:
        app_id = id(mount.app)
        child = children_by_id.get(app_id)
        if child is None:
            child = _MountedChild(mount.app)
            children_by_id[app_id] = child
            children.append(child)
        if mount.exact:
            # An ASGI application as endpoint: every method, the scope unchanged.
            routes.append(Route(mount.path, endpoint=child))
            continue
        if mount is not root:
            routes.append(Route(mount.path, endpoint=_SlashRedirect(mount.path)))
        routes.append(Mount(mount.path, app=child))

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        async with AsyncExitStack() as stack:
            for child in children:
                await stack.enter_async_context(child.lifespan())
            yield

    return _guarded_starlette(routes=routes, lifespan=lifespan, delegate=_mounted_guarded_child)


class _SlashRedirect:
    """ASGI endpoint redirecting a mount path to its trailing-slash form for any HTTP method.

    The ``Location`` is the deployment's ``root_path`` (server configuration)
    followed by the mount path and ``/``; nothing in it comes from the request.
    """

    def __init__(self, path: str) -> None:
        self._target = path + "/"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        root_path = str(scope.get("root_path") or "").rstrip("/")
        location = quote(f"{root_path}{self._target}", safe="/!$&'()*+,;=:@-._~")
        await Response(status_code=307, headers={"Location": location})(scope, receive, send)


def _mounted_guarded_child(app: object) -> bool:
    """Report whether a mount serves a child that applies the control-character guard itself."""
    return isinstance(app, _MountedChild) and _applies_guard(app.app)
