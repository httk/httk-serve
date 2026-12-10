"""Resolve site routes to static files and renderable content sources."""

from pathlib import Path, PurePosixPath

from httk.serve.web.model.config import SiteConfig
from httk.serve.web.model.page import ResolvedRoute

DEFAULT_CONTENT_EXTENSIONS: tuple[str, ...] = (".md", ".rst", ".html", ".httkweb")

_ROUTE_SUFFIXES = frozenset(DEFAULT_CONTENT_EXTENSIONS)
"""Request suffixes a content route key keeps when the matched source has another extension."""


def normalize_route(route: str) -> str:
    """Normalize a site route for lookup.

    :param route: Route text supplied by a caller or request.
    :return: Route without a leading slash, using ``index`` for the root.
    """
    normalized = route.lstrip("/").strip()
    if normalized in {"", "."}:
        return "index"
    return normalized


def _is_canonical_route(route: str) -> bool:
    """Report whether a decoded route names a path without aliases or hidden characters.

    One leading slash and one trailing slash are allowed. An empty segment
    (``//``), a ``.`` or ``..`` segment, a backslash, and a C0 control character
    or DEL are not: such a route answers ``404`` rather than reaching a file
    under another name.
    """
    if "\\" in route or any(ord(character) < 0x20 or ord(character) == 0x7F for character in route):
        return False
    path = route.removeprefix("/")
    if path == "":
        return True
    segments = path.split("/")
    if segments[-1] == "":
        segments.pop()
    return all(segment not in {"", ".", ".."} for segment in segments)


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def resolve_route(config: SiteConfig, route: str) -> ResolvedRoute:
    """Resolve a route against the configured static and content directories.

    A route holding an empty, ``.`` or ``..`` segment, a backslash or a control
    character resolves as missing. The route of a content match is derived from
    the matched source file relative to the content directory, so it names that
    file rather than repeating arbitrary request text.

    :param config: Site directory configuration.
    :param route: Route to resolve.
    :return: The matching static, content, or missing route description.
    """
    normalized = normalize_route(route)
    if not _is_canonical_route(route):
        return ResolvedRoute(kind="missing", route=normalized)

    static_relative = PurePosixPath(normalized)
    static_candidate = (config.static_dir / static_relative).resolve()
    if static_candidate.exists() and static_candidate.is_file() and _is_within(static_candidate, config.static_dir):
        return ResolvedRoute(kind="static", route=static_relative.as_posix(), source_path=static_candidate)

    content = _resolve_content_route(content_dir=config.content_dir, route=normalized)
    if content is not None:
        source_path, route_key = content
        return ResolvedRoute(kind="content", route=route_key, source_path=source_path)

    return ResolvedRoute(kind="missing", route=normalized)


def _resolve_content_route(content_dir: Path, route: str) -> tuple[Path, str] | None:
    """Find the content source of a normalized route and the route key it is served under.

    The key is the matched source path relative to ``content_dir``: with its
    extension when the route named the file exactly, otherwise without it,
    keeping only a requested suffix from the content-extension vocabulary (so
    ``page.html`` served from ``page.md`` stays ``page.html``), and keeping the
    route's trailing slash, which decides relative links.
    """
    route_path = Path(route)
    trailing = "/" if route.endswith("/") else ""

    if route_path.suffix:
        candidate = content_dir / route_path
        if candidate.exists() and candidate.is_file() and _is_within(candidate, content_dir):
            return candidate.resolve(), candidate.relative_to(content_dir).as_posix() + trailing

    for ext in DEFAULT_CONTENT_EXTENSIONS:
        candidate = (content_dir / route_path).with_suffix(ext)
        if candidate.exists() and candidate.is_file() and _is_within(candidate, content_dir):
            stem = candidate.relative_to(content_dir).with_suffix("").as_posix()
            suffix = route_path.suffix if route_path.suffix in _ROUTE_SUFFIXES else ""
            return candidate.resolve(), stem + suffix + trailing

    return None
