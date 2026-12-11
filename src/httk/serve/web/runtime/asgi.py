"""Adapt a site engine to Starlette request and lifecycle handling.

Every request is untrusted. A response never carries text taken from the
request: errors answer fixed plain text, a missing route answers the site's
own ``404`` page (rendered without request data) or ``Not Found``, and the
full diagnostics of a failure go only to the ``logging`` channel and to
``httk serve --check``.
"""

import json
import logging
import stat
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from mimetypes import guess_type
from pathlib import Path
from types import MappingProxyType
from urllib.parse import parse_qsl

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route, request_response
from starlette.types import Receive, Scope, Send

from httk.serve.http._body import BODY_NOT_JSON, BodyRejected, InvalidJson, parse_strict_json, read_bounded_body
from httk.serve.http._routing import _guarded_starlette
from httk.serve.http.fields import _combined_fields, validated_headers
from httk.serve.http.limits import DEFAULT_HTTP_LIMITS, HttpLimits, resolve_limits
from httk.serve.web.engine.site_engine import SiteEngine
from httk.serve.web.model.errors import NotFoundError
from httk.serve.web.model.page import PageResult
from httk.serve.web.model.request import HttpRequestContext
from httk.serve.web.widgets.table import (
    MAX_TABLE_RESPONSE_BYTES,
    TableContinuationError,
    TableContinuationExpired,
    TableProviderError,
    TableRequestRejected,
    TableRevisionMismatch,
    _no_duplicate_object_pairs,
)

MAX_POST_BODY_BYTES = 1_000_000
"""Default largest accepted page POST body in bytes (the ``request_body_bytes`` limit)."""

MAX_TABLE_POST_BODY_BYTES = 64_000
"""Largest accepted table pagination request body, further capped by ``request_body_bytes``."""

MAX_FORM_FIELDS = 1_000
"""Most fields accepted in an urlencoded or multipart page POST body."""

MAX_FORM_FILES = 100
"""Most file parts accepted in a multipart page POST body."""

DEFAULT_WEB_LIMITS: Mapping[str, int] = MappingProxyType(
    {
        "request_body_bytes": MAX_POST_BODY_BYTES,
        "json_depth": DEFAULT_HTTP_LIMITS["json_depth"],
    }
)
"""Default :class:`~httk.serve.http.limits.HttpLimits` of a site application.

The keys are those of :data:`~httk.serve.http.limits.DEFAULT_HTTP_LIMITS`; a
page POST body defaults to :data:`MAX_POST_BODY_BYTES`.
"""

DEFAULT_PAGE_HEADERS: Mapping[str, str] = MappingProxyType(
    {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "SAMEORIGIN",
    }
)
"""Headers added to every page, static file and error response of a site application."""

_RESERVED_PAGE_HEADERS = frozenset({"content-length", "content-type", "transfer-encoding"})
"""Response framing headers the application sets itself and an operator cannot override."""

_FIXED_TEXT = {
    400: "Bad Request",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Content Too Large",
    500: "Internal Server Error",
}

_PAGE_METHODS = "GET, HEAD, POST"
"""The methods a site page route answers; any other method gets ``405``."""

_LOGGER = logging.getLogger(__name__)


class _RejectedRequest(Exception):
    """A request refused with a fixed-text status before or instead of rendering."""

    def __init__(self, status_code: int) -> None:
        super().__init__(status_code)
        self.status_code = status_code


async def _handle_request(request: Request) -> Response:
    engine: SiteEngine = request.app.state.engine
    if request.method.upper() not in {"GET", "HEAD", "POST"}:
        return _fixed_response(request, 405, headers={"Allow": _PAGE_METHODS})
    path = request.path_params.get("path", "")
    try:
        postvars = await _extract_postvars(request, request.app.state.limits)
    except _RejectedRequest as rejected:
        return _fixed_response(request, rejected.status_code)
    request_context = HttpRequestContext(
        method=request.method,
        query=dict(request.query_params),
        postvars=postvars,
        headers=_combined_fields(request.headers.raw),
    )
    route = f"/{path}"
    try:
        # The leading slash makes a path such as "//page" keep its empty segment.
        resolved = await run_in_threadpool(engine.resolve, route)
        if resolved.kind == "static" and resolved.source_path is not None:
            static_response = await _static_response(request, resolved.source_path)
            if static_response is not None:
                return static_response
            return await _not_found(request, depth=path.count("/"))
        result = await run_in_threadpool(engine.render, route, request=request_context)
    except NotFoundError as exc:
        _LOGGER.debug("site route not found: %r", exc)
        return await _not_found(request, depth=path.count("/"))
    except Exception as exc:
        if request.app.debug:
            raise
        if _caused_by(exc, TableRequestRejected):
            _LOGGER.info("site page refused a request beyond the table bounds: %r", exc)
            return _fixed_response(request, 400)
        if _caused_by(exc, TableProviderError):
            _LOGGER.error("site page table provider failed: %r", exc, exc_info=exc)
            return _fixed_response(request, 500, text="Table provider could not load this page.")
        _LOGGER.error("site page could not be rendered: %r", exc, exc_info=exc)
        return _fixed_response(request, 500)
    return _page_response(request, result)


async def _static_response(request: Request, source_path: Path) -> Response | None:
    """Stream a resolved static file with the page headers without buffering it in memory.

    :param request: The page request, which selects the page headers.
    :param source_path: The resolved static file.
    :return: The file response, or ``None`` when the file vanished or is not a regular file.
    :raises OSError: If the file cannot be inspected or opened.
    """

    try:
        stat_result = await run_in_threadpool(source_path.stat)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(stat_result.st_mode):
        return None
    # FileResponse opens the file only after sending its headers: an unreadable
    # file must raise here, into the fixed 500, rather than start a 200.
    await run_in_threadpool(lambda: source_path.open("rb").close())
    content_type = guess_type(str(source_path))[0] or "application/octet-stream"
    headers = _response_headers(request, no_store=False)
    return FileResponse(source_path, media_type=content_type, headers=headers, stat_result=stat_result)


async def _not_found(request: Request, *, depth: int) -> Response:
    """Answer a missing route with the site's own ``404`` page, or plain ``Not Found``."""

    engine: SiteEngine = request.app.state.engine
    try:
        result = await run_in_threadpool(engine.render_not_found, depth=depth)
    except Exception as exc:
        _LOGGER.error("site 404 page could not be rendered: %r", exc, exc_info=exc)
        result = None
    if result is None:
        return _fixed_response(request, 404)
    return _page_response(request, result)


def _response_headers(request: Request, *, no_store: bool) -> dict[str, str]:
    """Return the site page headers, forcing ``Cache-Control: no-store`` when needed."""

    headers = dict(request.app.state.page_headers)
    if no_store or request.method.upper() not in {"GET", "HEAD"}:
        headers = {name: value for name, value in headers.items() if name.lower() != "cache-control"}
        headers["Cache-Control"] = "no-store"
    return headers


def _page_response(request: Request, result: PageResult) -> Response:
    """Answer a rendered page or static file with the page headers and, when needed, ``no-store``."""

    headers = _response_headers(request, no_store=result.no_store)
    return Response(
        content=result.body, status_code=result.status_code, media_type=result.content_type, headers=headers
    )


def _fixed_response(
    request: Request, status_code: int, *, text: str | None = None, headers: Mapping[str, str] | None = None
) -> Response:
    """Answer a fixed plain-text status, with the page headers, that carries nothing from the request."""

    response_headers = dict(request.app.state.page_headers)
    if request.method.upper() not in {"GET", "HEAD"}:
        response_headers = {name: value for name, value in response_headers.items() if name.lower() != "cache-control"}
        response_headers["Cache-Control"] = "no-store"
    response_headers.update(headers or {})
    content = _FIXED_TEXT[status_code] if text is None else text
    return Response(content, status_code=status_code, media_type="text/plain", headers=response_headers)


class _AnyMethod:
    """Route every request method to a handler, which answers a method it refuses itself.

    Starlette routes a plain function for ``GET`` only and refuses other
    methods with its own ``405``; an ASGI endpoint is routed for every method.

    :param handler: The request handler.
    """

    def __init__(self, handler: Callable[[Request], Awaitable[Response]]) -> None:
        self._app = request_response(handler)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Answer one request through the wrapped handler."""
        await self._app(scope, receive, send)


@asynccontextmanager
async def _engine_lifespan(app: Starlette):
    """Make ASGI startup/shutdown the owner of its site engine."""

    try:
        yield
    finally:
        engine: SiteEngine = app.state.engine
        engine.close()


def create_app(
    *,
    engine: SiteEngine,
    debug: bool = False,
    limits: HttpLimits | None = None,
    headers: Mapping[str, str | None] | None = None,
) -> Starlette:
    """Create the Starlette application for a site engine.

    Pages, static files and the application's own fixed-text answers carry
    :data:`~httk.serve.web.runtime.asgi.DEFAULT_PAGE_HEADERS` merged with
    ``headers``; a page that holds an expiring continuation token or was built
    from the request body or headers, and every answer to a request other than
    ``GET`` or ``HEAD``, also carries ``Cache-Control: no-store``.

    :param engine: Site engine owned by the ASGI application lifecycle.
    :param debug: Whether to enable Starlette debug responses.
    :param limits: Partial request limits merged onto
        :data:`~httk.serve.web.runtime.asgi.DEFAULT_WEB_LIMITS`.
    :param headers: Response headers to add or override on pages, static
        files and the application's fixed-text answers; a ``None`` value
        removes a default header.
    :return: Configured Starlette application.
    :raises TypeError: If ``limits`` or ``headers`` has a value of the wrong type.
    :raises ValueError: If ``limits`` names an unknown key or a non-positive
        value, or ``headers`` holds an invalid or framing header.
    """
    resolved_limits = resolve_limits(limits, DEFAULT_WEB_LIMITS)
    page_headers = _page_headers(headers)
    app = _guarded_starlette(
        debug=debug,
        lifespan=_engine_lifespan,
        routes=[
            Route("/_httk/serve/table/page", _AnyMethod(_handle_table_page)),
            Route("/_httk/serve/assets/{path:path}", _handle_widget_asset, methods=["GET"]),
            Route("/_httk/serve/{path:path}", _AnyMethod(_handle_reserved_httk_route)),
            Route("/{path:path}", _AnyMethod(_handle_request)),
        ],
    )
    app.state.engine = engine
    app.state.limits = resolved_limits
    app.state.page_headers = page_headers
    return app


def _page_headers(headers: Mapping[str, str | None] | None) -> Mapping[str, str]:
    """Merge operator header settings onto :data:`DEFAULT_PAGE_HEADERS` and validate them."""

    merged = {name.lower(): (name, value) for name, value in DEFAULT_PAGE_HEADERS.items()}
    if headers is not None:
        if not isinstance(headers, Mapping):
            raise TypeError("headers must be a mapping of header names to values or None")
        for name, value in headers.items():
            if not isinstance(name, str) or (value is not None and not isinstance(value, str)):
                raise TypeError("headers must map header names to string values or None")
            if name.lower() in _RESERVED_PAGE_HEADERS:
                raise ValueError("headers must not set Content-Type, Content-Length or Transfer-Encoding")
            if value is None:
                merged.pop(name.lower(), None)
            else:
                merged[name.lower()] = (name, value)
    return MappingProxyType(dict(validated_headers(merged.values())))


async def _handle_reserved_httk_route(request: Request) -> Response:
    # The route parameter, never request.url: building a URL strictly decodes the query string.
    if request.path_params.get("path", "").startswith("assets/"):
        return _fixed_response(request, 405, headers={"Allow": "GET, HEAD"})
    return _fixed_response(request, 404)


async def _handle_table_page(request: Request) -> Response:
    if request.method != "POST":
        return _table_error("Method not allowed.", status_code=405, headers={"Allow": "POST"})
    if _media_type(request) != "application/json":
        return _table_error("Table pagination requires application/json.", status_code=415)
    limit = min(MAX_TABLE_POST_BODY_BYTES, request.app.state.limits["request_body_bytes"])
    try:
        raw = await _read_body(request, limit=limit)
    except _RejectedRequest as rejected:
        if rejected.status_code == 413:
            return _table_error("Table pagination request is too large.", status_code=413)
        return _table_error("Invalid table pagination request.", status_code=400)
    try:
        payload = parse_strict_json(
            raw,
            request.app.state.limits["json_depth"],
            object_pairs_hook=_no_duplicate_object_pairs,
        )
    except InvalidJson:
        return _table_error("Invalid table pagination request.", status_code=400)
    try:
        engine: SiteEngine = request.app.state.engine
        result = await run_in_threadpool(engine.table_runtime.continuation, payload)
        response_bytes = json.dumps(result, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        if len(response_bytes) > MAX_TABLE_RESPONSE_BYTES:
            raise TableProviderError("provider response is too large")
    except TableContinuationExpired:
        return _table_error("Table pagination link has expired. Reload the page and try again.", status_code=410)
    except TableRevisionMismatch:
        return _table_error("Table data changed. Reload the page and try again.", status_code=409)
    except TableContinuationError:
        return _table_error("Invalid table pagination request.", status_code=400)
    except TableProviderError:
        return _table_error("Table provider could not load this page.", status_code=500)
    except Exception:
        return _table_error("Table provider could not load this page.", status_code=500)
    return JSONResponse(result, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


async def _handle_widget_asset(request: Request) -> Response:
    path = request.path_params.get("path", "")
    engine: SiteEngine = request.app.state.engine
    asset = engine.widget_assets.get(path)
    if asset is None:
        return _fixed_response(request, 404)
    return Response(
        asset.content,
        media_type=asset.content_type,
        headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"},
    )


def _table_error(message: str, *, status_code: int, headers: dict[str, str] | None = None) -> Response:
    response_headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    response_headers.update(headers or {})
    return Response(message, status_code=status_code, media_type="text/plain", headers=response_headers)


async def _read_body(request: Request, *, limit: int) -> bytes:
    """Read a request body of at most ``limit`` bytes through the neutral bounded reader.

    A ``Content-Length`` must be decimal digits only and within the limit
    before anything is read, and the stream is counted chunk by chunk, so a
    chunked body is bounded too.

    :param request: The request whose body is read once.
    :param limit: Largest accepted body in bytes.
    :return: The complete body.
    :raises _RejectedRequest: With ``413`` for a body over the limit and ``400``
        for a malformed ``Content-Length`` or an incomplete body.
    """
    content_length = _combined_fields(request.headers.raw).get("content-length")
    try:
        return await read_bounded_body(request.stream(), content_length, limit)
    except BodyRejected as error:
        raise _RejectedRequest(413 if error.status == 413 else 400) from None


def _caused_by(error: BaseException, kind: type[BaseException]) -> bool:
    """Report whether ``error`` or an exception in its ``__cause__`` chain is a ``kind``."""

    current: BaseException | None = error
    while current is not None:
        if isinstance(current, kind):
            return True
        current = current.__cause__
    return False


async def _single_chunk(content: bytes) -> AsyncGenerator[bytes, None]:
    yield content


def _media_type(request: Request) -> str | None:
    """Return the lowercase media type of the request body, or ``None`` for conflicting ``Content-Type`` fields.

    A body with several ``Content-Type`` fields is refused rather than parsed
    by whichever field comes first.
    """
    values = request.headers.getlist("content-type")
    if len(values) > 1:
        return None
    return values[0].split(";", 1)[0].strip().lower() if values else ""


async def _extract_postvars(request: Request, limits: Mapping[str, int]) -> dict[str, str]:
    """Read and parse a page POST body within ``limits`` into string values.

    Every content type is read through the bounded reader. Urlencoded and
    multipart bodies keep at most :data:`MAX_FORM_FIELDS` fields (and
    :data:`MAX_FORM_FILES` files); a multipart file field maps to its file name
    and its content is discarded. A JSON object body is parsed strictly within
    ``json_depth`` and keeps its scalar members. A body that is merely
    malformed parses as no values; one that breaks a bound is refused.

    :param request: The page request; only a ``POST`` body is read.
    :param limits: Resolved request limits.
    :return: The posted values by field name.
    :raises _RejectedRequest: With ``413`` for a body over ``request_body_bytes``
        and ``400`` for a malformed ``Content-Length`` or a body beyond a field,
        file, nesting or number bound.
    """
    if request.method.upper() != "POST":
        return {}

    raw = await _read_body(request, limit=limits["request_body_bytes"])
    media_type = _media_type(request)
    if media_type is None:
        raise _RejectedRequest(400)

    if media_type == "application/x-www-form-urlencoded":
        body = raw.decode("utf-8", errors="replace")
        try:
            pairs = parse_qsl(body, keep_blank_values=True, max_num_fields=MAX_FORM_FIELDS)
        except ValueError:
            raise _RejectedRequest(400) from None
        return dict(pairs)

    if media_type == "application/json":
        try:
            payload = parse_strict_json(raw, limits["json_depth"])
        except InvalidJson as error:
            if str(error) == BODY_NOT_JSON:
                return {}
            raise _RejectedRequest(400) from None
        if isinstance(payload, dict):
            out_json: dict[str, str] = {}
            for key, value in payload.items():
                if isinstance(value, (str, int, float, bool)) or value is None:
                    out_json[str(key)] = "" if value is None else str(value)
            return out_json
        return {}

    if media_type == "multipart/form-data":
        parser = MultiPartParser(
            request.headers,
            _single_chunk(raw),
            max_files=MAX_FORM_FILES,
            max_fields=MAX_FORM_FIELDS,
            max_part_size=limits["request_body_bytes"],
        )
        try:
            form = await parser.parse()
        except MultiPartException:
            raise _RejectedRequest(400) from None
        except Exception:
            return {}
        try:
            out_form: dict[str, str] = {}
            for key, value in form.multi_items():
                if isinstance(value, UploadFile):
                    # Keep uploads explicit and compact in postvars.
                    out_form[str(key)] = value.filename or ""
                else:
                    out_form[str(key)] = str(value)
            return out_form
        finally:
            await form.close()

    return {}
