"""Provide lightweight HTTP applications independent of website sources."""

import hashlib
import inspect
import json
import re
import stat
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, Response
from starlette.routing import Route

from ._routing import _guarded_starlette
from .accept import best_quality_matching_parameters, parse_accept, parse_media_type
from .apptypes import ServeApp
from .fields import _combined_fields, validated_headers

type JsonDocument = Mapping[str, object]
type JsonDocumentFactory = Callable[[], JsonDocument | Awaitable[JsonDocument]]

_HEADER_TEXT = re.compile(r"[\t\x20-\x7e]+")
"""Visible ASCII, space and horizontal tab: an operator-configured header value."""

_PROFILE_IRI = re.compile(r"[\x21-\x7e]+")
"""A profile IRI placed between ``<`` and ``>``: visible ASCII without ``<``, ``>`` or ``"``."""


def _operator_header(setting: str, name: str, value: str) -> None:
    """Validate one operator-configured response header at construction.

    :param setting: Constructor argument name used in the error message.
    :param name: Response header name.
    :param value: Response header value.
    :raises ValueError: If the value is not a non-empty single-line field value of visible ASCII.
    """
    try:
        validated_headers(((name, value),))
    except ValueError as error:
        raise ValueError(f"{setting} must be a non-empty single-line header value") from error
    if _HEADER_TEXT.fullmatch(value) is None:
        raise ValueError(f"{setting} must contain only visible ASCII, spaces and tabs")


def _canonical_get_path(path: object) -> str:
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or "//" in path
        or "?" in path
        or "#" in path
        or "%" in path
        or "\\" in path
        or any(ord(character) < 32 or ord(character) == 127 for character in path)
        or any(part in {".", ".."} for part in path.split("/"))
    ):
        raise ValueError("JSON URL path must be a canonical root-relative path")
    return path


def _combined(request: Request, name: str) -> str | None:
    """Return a request field's combined value, or ``None`` when it was not sent."""
    return _combined_fields(request.headers.raw).get(name)


def _accepts_media_type(header: str | None, response_media_type: str) -> bool:
    if header is None or not header.strip():
        return True
    response_major, response_minor, response_parameters = parse_media_type(response_media_type)
    ranges = parse_accept(header)
    quality = best_quality_matching_parameters(ranges, response_major, response_minor, response_parameters)
    return quality is not None and quality > 0


def _etag_matches(header: str | None, etag: str) -> bool:
    if header is None:
        return False
    return any(candidate.strip().removeprefix("W/") in {"*", etag} for candidate in header.split(","))


def json_get_app(
    document: JsonDocument | JsonDocumentFactory,
    *,
    path: str = "/",
    media_type: str = "application/json",
    profile: str | None = None,
    cache_control: str | None = "public, max-age=60",
    cors_allow_origin: str | None = "*",
    debug: bool = False,
) -> ServeApp:
    """Create a lightweight application serving one live JSON document.

    Every response header is built from these settings and the served
    document, never from the request. Requests that reach no route get
    Starlette's plain-text ``404``/``405``, an unacceptable ``Accept`` the
    fixed plain-text ``406``, trailing-slash variants of the route are not
    redirected, and a decoded path holding a C0 control character or DEL
    answers the plain ``404`` before routing.

    :param document: JSON mapping or live zero-argument document factory.
    :param path: Canonical root-relative route, normally ``/`` for mounting.
    :param media_type: JSON response media type, including optional parameters.
    :param profile: Optional profile IRI emitted as an RFC 6906 ``Link`` header.
    :param cache_control: Optional ``Cache-Control`` response value.
    :param cors_allow_origin: Optional ``Access-Control-Allow-Origin`` value.
    :param debug: Whether Starlette debug responses are enabled. Starlette's
        debug error page renders request headers, bodies and frame locals, so
        it must never be enabled on a reachable deployment.
    :return: A mountable application serving the declared JSON resource.
    :raises TypeError: If ``document`` is neither a mapping nor a callable.
    :raises ValueError: If ``path`` is not canonical, ``media_type`` is not a
        JSON media type, or a header setting is not a valid single-line
        visible-ASCII header value (``profile`` also without spaces, ``<``,
        ``>`` or ``"``).
    """
    route_path = _canonical_get_path(path)
    if not isinstance(document, Mapping) and not callable(document):
        raise TypeError("document must be a mapping or zero-argument document factory")
    parse_media_type(media_type)
    _operator_header("media_type", "Content-Type", media_type)
    for name, value in (
        ("profile", profile),
        ("cache_control", cache_control),
        ("cors_allow_origin", cors_allow_origin),
    ):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{name} must be a non-empty string or None")
    if profile is not None:
        if _PROFILE_IRI.fullmatch(profile) is None or any(character in profile for character in '<>"'):
            raise ValueError('profile must be an IRI of visible ASCII without spaces, "<", ">" or \'"\'')
        _operator_header("profile", "Link", f'<{profile}>; rel="profile"')
    if cache_control is not None:
        _operator_header("cache_control", "Cache-Control", cache_control)
    if cors_allow_origin is not None:
        _operator_header("cors_allow_origin", "Access-Control-Allow-Origin", cors_allow_origin)

    async def json_document(request: Request) -> Response:
        if not _accepts_media_type(_combined(request, "accept"), media_type):
            headers = {"Vary": "Accept", "X-Content-Type-Options": "nosniff"}
            if cors_allow_origin is not None:
                headers["Access-Control-Allow-Origin"] = cors_allow_origin
            return Response("Not Acceptable", status_code=406, media_type="text/plain", headers=headers)
        value = document() if callable(document) else document
        if inspect.isawaitable(value):
            value = await value
        if not isinstance(value, Mapping):
            raise TypeError("the JSON document factory must return a mapping")
        content = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        etag = f'"{hashlib.sha256(content).hexdigest()}"'
        headers = {"ETag": etag, "Vary": "Accept", "X-Content-Type-Options": "nosniff"}
        if cache_control is not None:
            headers["Cache-Control"] = cache_control
        if cors_allow_origin is not None:
            headers["Access-Control-Allow-Origin"] = cors_allow_origin
        if profile is not None:
            headers["Link"] = f'<{profile}>; rel="profile"'
        if _etag_matches(_combined(request, "if-none-match"), etag):
            return Response(status_code=304, headers=headers)
        return Response(content, media_type=media_type, headers=headers)

    app = _guarded_starlette(debug=debug, routes=[Route(route_path, json_document, methods=["GET"])])
    app.state.json_document = document
    return app


def jsonld_get_app(
    document: JsonDocument | JsonDocumentFactory,
    *,
    path: str = "/",
    media_type: str = "application/ld+json",
    profile: str | None = None,
    cache_control: str | None = "public, max-age=60",
    cors_allow_origin: str | None = "*",
    debug: bool = False,
) -> ServeApp:
    """Create a lightweight application serving one live JSON-LD document.

    :param document: JSON-LD mapping or live zero-argument document factory.
    :param path: Canonical root-relative route, normally ``/`` for mounting.
    :param media_type: JSON-LD response media type, including optional parameters.
    :param profile: Optional profile IRI emitted as an RFC 6906 ``Link`` header.
    :param cache_control: Optional ``Cache-Control`` response value.
    :param cors_allow_origin: Optional ``Access-Control-Allow-Origin`` value.
    :param debug: Whether Starlette debug responses are enabled. Starlette's
        debug error page renders request headers, bodies and frame locals, so
        it must never be enabled on a reachable deployment.
    :return: A mountable application serving the declared JSON-LD resource.
    :raises ValueError: If ``media_type`` is not ``application/ld+json`` or
        :func:`json_get_app` rejects a setting.
    """
    _major, minor, _parameters = parse_media_type(media_type)
    if minor != "ld+json":
        raise ValueError("media_type must be application/ld+json, optionally with parameters")
    return json_get_app(
        document,
        path=path,
        media_type=media_type,
        profile=profile,
        cache_control=cache_control,
        cors_allow_origin=cors_allow_origin,
        debug=debug,
    )


def create_file_map_app(files: Mapping[str, str | Path], *, debug: bool = False) -> ServeApp:
    """Create an application exposing only explicitly mapped files.

    A request for any other path, or for a mapped file that no longer exists,
    gets the plain-text ``404``; a method other than ``GET`` the plain ``405``.
    Trailing-slash variants are not redirected, and a decoded path holding a
    C0 control character or DEL answers the plain ``404`` before routing.

    :param files: Root-relative URL paths mapped to filesystem paths.
    :param debug: Whether Starlette debug responses are enabled. Starlette's
        debug error page renders request headers, bodies and frame locals, so
        it must never be enabled on a reachable deployment.
    :return: A mountable application serving the declared files.
    :raises TypeError: If ``files`` is not a mapping or a value is not a path.
    :raises ValueError: If a URL path is not canonical or is repeated.
    """
    if not isinstance(files, Mapping):
        raise TypeError("files must be a mapping of URL paths to filesystem paths")
    routes: list[Route] = []
    seen: set[str] = set()
    for url_path, file_path in files.items():
        if (
            not isinstance(url_path, str)
            or not url_path.startswith("/")
            or url_path == "/"
            or url_path.endswith("/")
            or "?" in url_path
            or "#" in url_path
            or "%" in url_path
            or "\\" in url_path
            or "//" in url_path
            or any(ord(character) < 32 or ord(character) == 127 for character in url_path)
            or any(part in {".", ".."} for part in url_path.split("/"))
        ):
            raise ValueError("file-map URL paths must be canonical root-relative file paths")
        if url_path in seen:
            raise ValueError(f"duplicate file-map URL path: {url_path!r}")
        if not isinstance(file_path, str | Path):
            raise TypeError("file-map values must be str or Path filesystem paths")
        target = Path(file_path)

        async def mapped_file(_request: Request, *, path: Path = target) -> Response:
            try:
                stat_result = await run_in_threadpool(path.stat)
            except (FileNotFoundError, NotADirectoryError):
                return Response(
                    "Not Found",
                    status_code=404,
                    media_type="text/plain",
                    headers={"X-Content-Type-Options": "nosniff"},
                )
            except OSError:
                if debug:
                    raise
                return Response(
                    "Internal Server Error",
                    status_code=500,
                    media_type="text/plain",
                    headers={"X-Content-Type-Options": "nosniff"},
                )
            if not stat.S_ISREG(stat_result.st_mode):
                return Response(
                    "Not Found",
                    status_code=404,
                    media_type="text/plain",
                    headers={"X-Content-Type-Options": "nosniff"},
                )
            try:
                await run_in_threadpool(lambda: path.open("rb").close())
            except OSError:
                if debug:
                    raise
                return Response(
                    "Internal Server Error",
                    status_code=500,
                    media_type="text/plain",
                    headers={"X-Content-Type-Options": "nosniff"},
                )
            return FileResponse(path, stat_result=stat_result, headers={"X-Content-Type-Options": "nosniff"})

        mapped_file.__name__ = f"mapped_file_{len(routes)}"
        routes.append(Route(url_path, mapped_file, methods=["GET"]))
        seen.add(url_path)
    return _guarded_starlette(debug=debug, routes=routes)


__all__ = [
    "JsonDocument",
    "JsonDocumentFactory",
    "create_file_map_app",
    "json_get_app",
    "jsonld_get_app",
]
