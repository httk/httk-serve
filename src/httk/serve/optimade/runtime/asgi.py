"""Mount-aware Starlette runtime for the generic OPTIMADE engine."""

import ipaddress
import json
import logging
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlsplit

from httk.core.report import collect_reports
from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from httk.serve.http._routing import _guarded_starlette

from ..endpoints.error import format_optimade_error
from ..endpoints.meta import merge_collected_warnings
from ..engine.processing import SnapshotCutoff, process
from ..engine.validate import determine_optimade_version, redirect_url_version
from ..model.config import OptimadeConfig
from ..model.errors import OptimadeError
from ..model.request import _REQUEST_ORIGIN, EndpointResponse, RawRequest
from ..model.results import QueryFunction
from ..model.versions import optimade_default_version
from ..schema.served import ServedSchema

_MAX_CORS_ORIGINS = 32
_MAX_CORS_ORIGIN_LENGTH = 255
_MAX_ALLOWED_HOSTS = 32
_MAX_HOST_LENGTH = 261  # a 255-character name or bracketed address, ':' and a 5-digit port
_LOGGER = logging.getLogger(__name__)

# A DNS name or IPv4 address (lowercased before matching), with an optional trailing dot.
_HOSTNAME_RE = re.compile(r'[a-z0-9_-]+(?:\.[a-z0-9_-]+)*\.?')
_PORT_RE = re.compile(r'[0-9]{1,5}')
# The hosts a request may name without a configured base URL when
# allowed_hosts is None, besides the address the connection was accepted on.
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# Whether the operator was already told that a request was refused for its Host.
_host_refusal_logged: list[bool] = [False]
_HOST_REFUSAL = "The Host header of this request does not name a host this service answers for."


def _normalized_root_path(root_path: object) -> str:
    """Normalize the ASGI mount path without consulting the request path."""
    if root_path in (None, "", "/"):
        return ""
    if not isinstance(root_path, str):
        raise ValueError("ASGI root_path must be a string")
    if (
        not root_path.startswith("/")
        or "\\" in root_path
        or "?" in root_path
        or "#" in root_path
        or any(ord(character) < 32 or ord(character) == 127 for character in root_path)
    ):
        raise ValueError("ASGI root_path must be an absolute path without query or fragment")
    segments = root_path.split("/")
    if any(segment in (".", "..") for segment in segments):
        raise ValueError("ASGI root_path must not contain dot segments")
    return root_path.strip("/")


def _mount_path(request: Request) -> str:
    """Return the slash-terminated, path-absolute mount path of the request."""
    root_path = _normalized_root_path(request.scope.get("root_path", ""))
    return "/" + root_path + "/" if root_path else "/"


def _host_headers(scope: Scope) -> list[str]:
    """Return every ``Host`` header in ``scope``, decoded as Latin-1."""
    return [
        value.decode("latin-1")
        for name, value in scope.get("headers", ())
        if isinstance(name, bytes) and name.lower() == b"host" and isinstance(value, bytes)
    ]


def _host_header(scope: Scope) -> str | None:
    """Return the request's single ``Host`` header, decoded as Latin-1, or ``None``."""
    headers = _host_headers(scope)
    return headers[0] if len(headers) == 1 else None


def _render_host(host: str, port: int | None, scheme: str) -> str:
    """Render a normalized host and port as a URL authority, omitting the scheme's default port."""
    rendered = f"[{host}]" if ":" in host else host
    if port is None or port == {"http": 80, "https": 443}[scheme]:
        return rendered
    return f"{rendered}:{port}"


def _implicit_baseurl(request: Request) -> str:
    """Return the request-derived base URL from the ASGI scope, never from ``request.url``.

    Starlette's ``request.url`` decodes the raw query string as strict UTF-8,
    so it is not used. The authority is the ``Host`` header when it is a
    well-formed host (normalized), otherwise the ASGI ``server`` address.
    """
    scope = request.scope
    scheme = "https" if scope.get("scheme") == "https" else "http"
    header = _host_header(scope)
    pair = _split_host(header) if header is not None else None
    netloc = ""
    if pair is not None:
        netloc = _render_host(pair[0], pair[1], scheme)
    else:
        server = scope.get("server")
        if isinstance(server, tuple | list) and len(server) == 2 and isinstance(server[0], str):
            bound = _split_host(server[0], bare_ipv6=True)
            port = server[1] if isinstance(server[1], int) else None
            if bound is not None:
                netloc = _render_host(bound[0], port, scheme)
    return f"{scheme}://{netloc}" + _mount_path(request)


def _canonical_cors_origin(origin: object) -> str:
    if not isinstance(origin, str) or not origin or len(origin) > _MAX_CORS_ORIGIN_LENGTH:
        raise ValueError("CORS origins must be non-empty HTTP(S) origins within the configured length limit")
    if (
        origin != origin.strip()
        or "\\" in origin
        or any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in origin)
        or "?" in origin
        or "#" in origin
    ):
        raise ValueError("CORS origins must not contain whitespace, control characters, paths, queries, or fragments")

    parsed = urlsplit(origin)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname is None
        or "*" in parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
    ):
        raise ValueError("CORS origins must be exact HTTP(S) origins without credentials or a path")
    try:
        port = parsed.port
    except ValueError as ex:
        raise ValueError("CORS origin has an invalid port") from ex
    if parsed.netloc.endswith(":"):
        raise ValueError("CORS origin has an invalid port")

    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    if any(ord(char) > 127 for char in host):
        raise ValueError("CORS origin host must be ASCII; use browser-compatible punycode")
    rendered_host = f"[{host}]" if ":" in host else host
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{rendered_host}"
    return f"{scheme}://{rendered_host}:{port}"


def _validated_cors_origins(origins: object) -> tuple[str, ...]:
    if not isinstance(origins, tuple):
        raise ValueError("cors_origins must be a tuple of exact origins")
    if len(origins) > _MAX_CORS_ORIGINS:
        raise ValueError("cors_origins exceeds the configured origin count limit")
    return tuple(dict.fromkeys(_canonical_cors_origin(origin) for origin in origins))


def _valid_ipv6(address: str) -> str | None:
    """Return the canonical compressed IPv6 address if ``address`` is valid without a zone id."""
    if "%" in address:
        return None
    try:
        return ipaddress.IPv6Address(address).compressed
    except ValueError:
        return None


def _split_host(value: str, *, bare_ipv6: bool = False) -> tuple[str, int | None] | None:
    """Split ``host[:port]`` into a normalized host and an optional port, or ``None`` if malformed.

    The host is a DNS name or IPv4 address (lowercased, without a trailing
    dot) or a bracketed IPv6 address (canonical compressed form, without the
    brackets); ``bare_ipv6`` also admits an unbracketed IPv6 address without a
    port.
    """
    if not value or len(value) > _MAX_HOST_LENGTH or not value.isascii():
        return None
    value = value.lower()
    port_text: str | None = None
    if value.startswith("["):
        address, bracket, rest = value[1:].partition("]")
        canonical = _valid_ipv6(address) if bracket else None
        if canonical is None:
            return None
        host = canonical
        if rest:
            if not rest.startswith(":"):
                return None
            port_text = rest[1:]
    elif bare_ipv6 and value.count(":") > 1:
        canonical = _valid_ipv6(value)
        if canonical is None:
            return None
        host = canonical
    else:
        host, colon, port = value.partition(":")
        if colon:
            port_text = port
        if _HOSTNAME_RE.fullmatch(host) is None:
            return None
        host = host.rstrip(".")
    if port_text is None:
        return host, None
    if _PORT_RE.fullmatch(port_text) is None or not 0 < int(port_text) <= 65535:
        return None
    return host, int(port_text)


def _validated_allowed_hosts(hosts: object) -> frozenset[tuple[str, int | None]] | None:
    """Validate ``allowed_hosts`` into normalized ``(host, port)`` pairs; ``None`` admits any host."""
    if hosts is None:
        return frozenset((host, None) for host in _LOOPBACK_HOSTS)
    if not isinstance(hosts, tuple):
        raise ValueError("allowed_hosts must be None or a tuple of host names")
    if len(hosts) > _MAX_ALLOWED_HOSTS:
        raise ValueError("allowed_hosts exceeds the configured host count limit")
    if "*" in hosts:
        if hosts != ("*",):
            raise ValueError("allowed_hosts must be ('*',) alone to admit any host")
        return None
    pairs = []
    for host in hosts:
        pair = _split_host(host, bare_ipv6=True) if isinstance(host, str) else None
        if pair is None:
            raise ValueError(
                "allowed_hosts entries must be ASCII host names, IPv4 addresses or IPv6 addresses, "
                "each with an optional :port"
            )
        pairs.append(pair)
    return frozenset(pairs)


def _host_allowed(request: Request) -> bool:
    """Return whether the request's ``Host`` names a host in the application's allow-list.

    A request without a ``Host`` header is admitted: its links derive from
    the address the connection was accepted on. A request carrying more than
    one ``Host`` header is always refused (RFC 9112 section 3.2). With the
    default allow-list, that address (the ASGI ``server`` host) is admitted as
    a host too.
    """
    headers = _host_headers(request.scope)
    if len(headers) > 1:
        return False
    allowed: frozenset[tuple[str, int | None]] | None = request.app.state.allowed_hosts
    if allowed is None:
        return True
    if not headers:
        return True
    pair = _split_host(headers[0])
    if pair is None:
        return False
    host, port = pair
    if (host, None) in allowed or (host, port) in allowed:
        return True
    if request.app.state.allowed_hosts_default:
        server = request.scope.get("server")
        # A Unix-socket path is never a host name: the grammar rejects its '/'.
        if isinstance(server, tuple | list) and len(server) == 2 and isinstance(server[0], str):
            bound = _split_host(server[0], bare_ipv6=True)
            return bound is not None and bound[0] == host
    return False


def _log_host_refusal() -> None:
    """Tell the operator, once per process, why requests are refused for their ``Host``."""
    if not _host_refusal_logged[0]:
        _host_refusal_logged[0] = True
        _LOGGER.warning(
            "refused a request whose Host header is not in allowed_hosts; when the service is reached under "
            "another name, set its public URL (--public-url, or baseurl) or allowed_hosts (--allowed-host)"
        )


# Location query characters left as they are; everything else, including '#'
# and any non-ASCII byte, is percent-encoded from the raw bytes.
_LOCATION_QUERY_SAFE = ":/%?=@[]!$&'()*+,;"


def _location_query(scope: Scope) -> str:
    """Return ``?`` and the raw query string percent-encoded for a ``Location``, or ``""``.

    The bytes are encoded as received, so a query that is not UTF-8 is
    carried without being decoded.
    """
    raw = scope.get("query_string", b"")
    if not isinstance(raw, bytes) or not raw:
        return ""
    return "?" + quote(raw, safe=_LOCATION_QUERY_SAFE)


def _redirectable(path: str, schema: ServedSchema) -> bool:
    """Return whether an unversioned ``path`` has the shape of an endpoint the versioned API serves.

    The first segment must be ``links``, ``info`` (optionally followed by a
    served entry type), ``partial_data`` followed by a served entry type, or
    a served entry, revision or alternative endpoint (followed by anything,
    such as an entry id). No segment may be ``.`` or ``..``, which a client
    would resolve in ``Location`` outside the API.
    """
    if any(segment in (".", "..") for segment in path.split("/")):
        return False
    segments = path.strip("/").split("/")
    entries = (*schema.all_entries, *schema.revision_endpoints, *schema.alt_endpoints)
    first, rest = segments[0], segments[1:]
    if first == "links":
        return not rest
    if first == "info":
        return not rest or (len(rest) == 1 and rest[0] in entries)
    if first == "partial_data":
        return bool(rest) and rest[0] in entries
    return first in entries


class _VaryOriginMiddleware:
    """Add the cache key required for every configured Origin-bearing request."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not any(name.lower() == b"origin" for name, _value in scope["headers"]):
            await self.app(scope, receive, send)
            return

        async def send_with_vary(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                vary = {value.strip().lower() for value in headers.get("vary", "").split(",")}
                if "origin" not in vary and "*" not in vary:
                    headers.add_vary_header("Origin")
            await send(message)

        await self.app(scope, receive, send_with_vary)


_SERIALIZATION_DETAIL = "The response could not be serialized."
_SERIALIZATION_FAILURE = json.dumps(
    {"errors": [{"status": "500", "title": "Internal server error", "detail": _SERIALIZATION_DETAIL}]}
)


def _json_format(response: Any) -> str:
    return json.dumps(response, indent=4, separators=(',', ': '), sort_keys=True, allow_nan=False)


def _render(output: EndpointResponse) -> Response:
    if output.content_type in ('application/vnd.api+json', 'application/json'):
        body = _json_format(output.json_response)
    else:
        body = output.content if output.content is not None else ""
    return Response(
        content=body,
        status_code=output.response_code,
        media_type=output.content_type,
        headers={"X-Content-Type-Options": "nosniff"},
    )


def _error_output(ex: Exception, request: RawRequest, config: OptimadeConfig) -> EndpointResponse:
    try:
        version = determine_optimade_version(request)
    except Exception:
        return format_optimade_error(ex, request, config, version=optimade_default_version)
    try:
        return format_optimade_error(ex, request, config, version=version)
    except Exception:
        return format_optimade_error(ex, request, config, version=optimade_default_version)


async def _handle_request(request: Request) -> Response:
    state = request.app.state
    path = request.path_params.get("path", "")
    # request.url is rebuilt from the decoded path, so a decoded '?' or '#' there
    # would corrupt its query; take the raw query string from the scope.
    querystr = request.scope.get("query_string", b"").decode("latin-1")

    host_refused = False
    if state.baseurl is not None:
        baseurl = state.baseurl
        redirect_base = baseurl
    elif _host_allowed(request):
        baseurl = _implicit_baseurl(request)
        # Relative (path-absolute) redirect within the mount: it does not depend
        # on the Host header or scheme seen behind a proxy.
        redirect_base = _mount_path(request)
    else:
        # Logged outside the request's report collection, so it stays server-side.
        _log_host_refusal()
        host_refused = True
        baseurl = redirect_base = _mount_path(request)

    raw_request = RawRequest(
        baseurl=baseurl,
        representation="/" + path + ("?" + querystr if querystr else ""),
        relurl="/" + path,
        querystr=querystr,
        query=dict(request.query_params),
    )

    # Backends resolve root-relative locations (a stored adapter's data_url)
    # against the same origin the response links use.
    parsed_baseurl = urlsplit(baseurl)
    origin_token = _REQUEST_ORIGIN.set(f"{parsed_baseurl.scheme}://{parsed_baseurl.netloc}")
    try:
        with collect_reports(level=state.report_level, context_levels=state.report_context_levels):
            try:
                if host_refused:
                    raise OptimadeError(_HOST_REFUSAL, 400, "Bad request", source={"header": "Host"})
                url_version = redirect_url_version(raw_request)
                if url_version is not None:
                    if not _redirectable(path, state.schema):
                        # Only a path the versioned API serves is repeated in Location.
                        raise OptimadeError("Request for non-existing endpoint.", 404, "Not Found")
                    return RedirectResponse(
                        redirect_base + url_version + "/" + quote(path.lstrip("/")) + _location_query(request.scope),
                        status_code=307,
                    )
                version = determine_optimade_version(raw_request)
                output = process(
                    raw_request,
                    state.query_function,
                    version,
                    state.config,
                    state.schema,
                    snapshot_cutoff_ns=state.snapshot_cutoff_ns,
                    debug=state.debug,
                )
            except Exception as ex:
                output = _error_output(ex, raw_request, state.config)
            if output.content_type in ('application/vnd.api+json', 'application/json') and isinstance(
                output.json_response, dict
            ):
                merge_collected_warnings(output.json_response)
    finally:
        _REQUEST_ORIGIN.reset(origin_token)

    try:
        return _render(output)
    except (TypeError, ValueError, RecursionError) as ex:
        # A value JSON cannot carry (NaN, Infinity, a non-JSON type, nesting too deep
        # for the encoder) fails the response, but still as a fixed JSON:API error.
        if state.debug:
            raise
        _LOGGER.error("OPTIMADE response could not be serialized: %s", type(ex).__name__)
        failure = OptimadeError(_SERIALIZATION_DETAIL, 500, "Internal server error")
        try:
            return _render(_error_output(failure, raw_request, state.config))
        except (TypeError, ValueError, RecursionError):
            # The configured metadata itself cannot be serialized: answer without it.
            return Response(
                content=_SERIALIZATION_FAILURE,
                status_code=500,
                media_type="application/vnd.api+json",
                headers={"X-Content-Type-Options": "nosniff"},
            )


def create_app(
    *,
    query_function: QueryFunction,
    config: OptimadeConfig,
    schema: ServedSchema,
    baseurl: str | None = None,
    debug: bool = False,
    report_level: str | int = "warning",
    report_context_levels: Mapping[str, str | int] | None = None,
    snapshot_cutoff_ns: SnapshotCutoff | None = None,
) -> Starlette:
    """Create a mount-aware ASGI application for an explicit schema and query callback.

    An explicit ``baseurl`` is authoritative. Without one, the application
    derives links from the request origin and ASGI ``root_path``, preserving the
    mount path and exactly one version segment. API endpoints requested under
    the unversioned base URL answer a 307 redirect to the same endpoint under
    ``/v1/`` (query string preserved, ``api_hint`` honored per the OPTIMADE
    version-negotiation rules), absolute below an explicit ``baseurl`` and
    otherwise relative within the mount; the base URL landing page and ``/versions`` are
    served at the unversioned base. Without a ``baseurl``, a request's ``Host``
    header must name a host in ``config.allowed_hosts`` (by default
    ``localhost``, ``127.0.0.1``, ``::1`` and the address the connection was
    accepted on, any port; ``("*",)`` admits any host), or it is answered with
    a fixed ``400``. A decoded path holding a control character answers a
    plain ``404`` and no trailing-slash redirects are made. The engine function
    :func:`~httk.serve.optimade.engine.processing.process` itself still serves
    unversioned requests for in-process callers. CORS remains disabled unless
    ``config.cors_origins`` contains a bounded exact allow-list; request report
    collections are merged into response warnings, including error responses.

    :param query_function: Callback that executes entry queries.
    :param config: Service and runtime configuration.
    :param schema: Required schema describing served entries and properties.
    :param baseurl: Authoritative public API base URL, or ``None`` for derivation.
    :param debug: Enable Starlette and backend diagnostics.
    :param report_level: Minimum report level collected per request.
    :param report_context_levels: Context-specific report levels.
    :param snapshot_cutoff_ns: Optional stored-backend snapshot capability.
    :return: Configured Starlette ASGI application.
    :raises ValueError: If configured CORS origins or allowed hosts are invalid or excessive.
    """
    if baseurl is not None and not baseurl.endswith("/"):
        baseurl += "/"

    cors_origins = _validated_cors_origins(config.cors_origins)
    allowed_hosts = _validated_allowed_hosts(config.allowed_hosts)

    app = _guarded_starlette(debug=debug, routes=[Route("/{path:path}", _handle_request, methods=["GET"])])
    # The embedding application owns logging configuration; core preserves
    # lastResort stderr output and scopes warning capture to each request.
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(cors_origins),
            allow_methods=["GET", "HEAD", "OPTIONS"],
            allow_headers=["Accept"],
            allow_credentials=False,
        )
        app.add_middleware(_VaryOriginMiddleware)
    app.state.query_function = query_function
    app.state.snapshot_cutoff_ns = snapshot_cutoff_ns
    app.state.config = config
    app.state.schema = schema
    app.state.baseurl = baseurl
    app.state.allowed_hosts = allowed_hosts
    app.state.allowed_hosts_default = config.allowed_hosts is None
    app.state.debug = debug
    app.state.report_level = report_level
    app.state.report_context_levels = {"optimade": "info"} if report_context_levels is None else report_context_levels
    return app
