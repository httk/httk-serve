"""Regression tests for first-principles untrusted-input and framing audit findings."""

import asyncio
import datetime
import decimal
import math
import os
import socket
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from definition_fixtures import served_schema
from fake_backend import FakeStore
from httk.core import FileEntry, FileRecord
from httk.core.optimade import FilterAst, parse_optimade_filter
from httk.store import EntryIdScheme, SqliteStore
from jinja2 import TemplateNotFound
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.types import ASGIApp, Message, Scope
from test_dsp_data_plane import DataHarness

from httk.serve import ASGIAppMount, compose_asgi_apps
from httk.serve.combined.api import _public_base_url
from httk.serve.combined.files import _download_name, create_files_app
from httk.serve.http import create_file_map_app, json_get_app
from httk.serve.http._body import BODY_LENGTH_INVALID, BodyRejected, read_bounded_body
from httk.serve.http._routing import _applies_guard, _guarded_starlette, _RejectControlCharacters
from httk.serve.http.openapi import (
    OpenAPIRequestError,
    OpenAPIResponse,
    OpenAPISchemaRegistry,
    create_openapi_app,
)
from httk.serve.http.webhook import (
    PinnedHttpsJsonPoster,
    WebhookTransportError,
    _parse_callback_url,
    _ResolvedAddress,
    _validate_callback_url,
    _WebhookTarget,
)
from httk.serve.optimade import BackendAdapter, EntrySource, OptimadeConfig, OptimadeError, create_asgi_app
from httk.serve.optimade.backend.execution import StoreResults
from httk.serve.optimade.backend.partial import PartialDimension, PartialValue
from httk.serve.optimade.backend.sources import _present
from httk.serve.optimade.endpoints.partial_data import generate_partial_data_reply
from httk.serve.optimade.engine._filter_errors import framed_property_error, unrecognized_filter_property
from httk.serve.optimade.engine.processing import _reject_hidden_filter_properties
from httk.serve.optimade.model.request import ValidatedParameters, ValidatedRequest
from httk.serve.optimade.runtime import asgi as optimade_asgi
from httk.serve.optimade.runtime.asgi import _json_format
from httk.serve.web.cli import _content_routes
from httk.serve.web.engine.site_engine import SiteEngine
from httk.serve.web.functions.python_module import PythonFunctionHandler
from httk.serve.web.model.config import SiteConfig
from httk.serve.web.publishing.static import publish_site
from httk.serve.web.templating._legacy_formatter import HttkTemplateFormatter
from httk.serve.web.templating.base import TemplateRenderInput
from httk.serve.web.templating.jinja2_engine import JinjaTemplateEngine
from httk.serve.web.widgets.core import WidgetContext
from httk.serve.web.widgets.loader import SiteWidgetLoader
from httk.serve.web.widgets.optimade_assets import _internal_root as optimade_internal_root
from httk.serve.web.widgets.optimade_fields import _link
from httk.serve.web.widgets.optimade_table import OptimadeTableProtocolError, _advanced_filter_help_url
from httk.serve.web.widgets.table import TableProtocolError, TableRuntime


def _raw_asgi_call(
    app: ASGIApp,
    *,
    method: str = "GET",
    path: str = "/",
    root_path: str = "",
    query_string: bytes = b"",
    headers: list[tuple[bytes, bytes]] | None = None,
    chunks: list[bytes] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Invoke an ASGI application directly with arbitrary raw headers and body chunks."""

    async def exercise() -> tuple[int, dict[str, str], bytes]:
        scope: Scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("latin-1", errors="replace"),
            "root_path": root_path,
            "query_string": query_string,
            "headers": headers or [],
            "client": ("127.0.0.1", 50000),
            "server": ("localhost", 8080),
        }
        pending = list(chunks or [b""])
        sent: list[Message] = []

        async def receive() -> Message:
            if pending:
                chunk = pending.pop(0)
                return {"type": "http.request", "body": chunk, "more_body": bool(pending)}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: Message) -> None:
            sent.append(message)

        await app(scope, receive, send)
        start = next(item for item in sent if item["type"] == "http.response.start")
        response_headers = {
            name.decode("latin-1").lower(): value.decode("latin-1") for name, value in start.get("headers", ())
        }
        body = b"".join(item.get("body", b"") for item in sent if item["type"] == "http.response.body")
        return int(start["status"]), response_headers, body

    return asyncio.run(exercise())


# --- 1. Bounded HTTP body framing ----------------------------------------------


def test_read_bounded_body_enforces_declared_content_length() -> None:
    """Both truncated and over-delivered request streams fail when Content-Length is declared."""

    async def receive_from(chunks: list[bytes]) -> bytes:
        async def stream():
            for chunk in chunks:
                yield chunk

        return await read_bounded_body(stream(), "10", 1024)

    with pytest.raises(BodyRejected, match="not received completely"):
        asyncio.run(receive_from([b'{"a":1}']))

    with pytest.raises(BodyRejected) as over:
        asyncio.run(receive_from([b"012345", b"6789EXTRA"]))
    assert over.value.detail == BODY_LENGTH_INVALID

    assert asyncio.run(receive_from([b"0123", b"456789"])) == b"0123456789"


# --- 2. Routing control-character guard delegation -----------------------------


def test_routing_guard_delegates_interior_newline_and_rejects_non_str_scope_paths() -> None:
    """Interior '%0A' delegates to self-guarded mounts while non-string scope paths answer 404 safely."""

    async def ok(_request: object) -> JSONResponse:
        return JSONResponse({"ok": True})

    child = _guarded_starlette(routes=[Route("/item", ok)])
    child.user_middleware.clear()
    child.add_middleware(
        _RejectControlCharacters,
        respond=lambda _scope, status: JSONResponse({"child_rejected": status}, status_code=status),
    )
    child.middleware_stack = child.build_middleware_stack()
    assert _applies_guard(child)

    composed = compose_asgi_apps([ASGIAppMount("/sub", child)])

    status, _headers, body = _raw_asgi_call(composed, path="/sub/item\nextra")
    assert status == 404
    assert body == b'{"child_rejected":404}'

    async def call_non_str_path() -> tuple[int, bytes]:
        sent: list[Message] = []

        async def receive() -> Message:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: Message) -> None:
            sent.append(message)

        bad_scope: Any = {"type": "http", "method": "GET", "path": None, "root_path": 123, "query_string": b""}
        await composed(bad_scope, receive, send)
        start = next(item for item in sent if item["type"] == "http.response.start")
        out = b"".join(item.get("body", b"") for item in sent if item["type"] == "http.response.body")
        return int(start["status"]), out

    assert asyncio.run(call_non_str_path()) == (404, b"Not Found")


# --- 3. OpenAPI duplicate Content-Type & truncated body ------------------------


def test_openapi_app_rejects_conflicting_content_types_and_truncated_bodies() -> None:
    """Duplicate Content-Type headers cannot smuggle non-JSON through '; charset=utf-8'."""
    schemas = OpenAPISchemaRegistry(
        (
            {
                "$id": "https://example.test/req",
                "type": "object",
                "required": ["v"],
                "properties": {"v": {"type": "string"}},
                "additionalProperties": False,
            },
            {
                "$id": "https://example.test/res",
                "type": "object",
                "required": ["v"],
                "properties": {"v": {"type": "string"}},
                "additionalProperties": False,
            },
            {"$id": "https://example.test/err", "type": "object", "required": ["detail"]},
        )
    )
    contract: dict[str, Any] = {
        "openapi": "3.1.0",
        "paths": {
            "/echo": {
                "post": {
                    "operationId": "echo",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"$ref": "https://example.test/req"}}},
                    },
                    "responses": {
                        "200": {
                            "description": "OK",
                            "content": {"application/json": {"schema": {"$ref": "https://example.test/res"}}},
                        },
                        "400": {
                            "description": "Bad",
                            "content": {"application/json": {"schema": {"$ref": "https://example.test/err"}}},
                        },
                        "415": {
                            "description": "Unsupported",
                            "content": {"application/json": {"schema": {"$ref": "https://example.test/err"}}},
                        },
                    },
                }
            }
        },
    }

    def handle_echo(body: dict[str, Any]) -> OpenAPIResponse:
        return OpenAPIResponse(200, {"v": body["v"]})

    def on_error(err: OpenAPIRequestError) -> OpenAPIResponse:
        return OpenAPIResponse(err.status, {"detail": err.detail})

    app = create_openapi_app(
        contract, schemas=schemas, operations={"echo": handle_echo}, request_error_handler=on_error
    )

    status, _headers, err_body = _raw_asgi_call(
        app,
        method="POST",
        path="/echo",
        headers=[
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-type", b"text/plain"),
        ],
        chunks=[b'{"v":"ok"}'],
    )
    assert status == 400
    assert b"application/json" in err_body

    ok_status, _ok_headers, ok_body = _raw_asgi_call(
        app,
        method="POST",
        path="/echo",
        headers=[(b"content-type", b"application/json; charset=utf-8")],
        chunks=[b'{"v":"ok"}'],
    )
    assert (ok_status, ok_body) == (200, b'{"v":"ok"}')

    # ASGI does not require lowercase header names: one mixed-case field is accepted,
    # and two fields in different cases are still two fields.
    mixed_status, _mixed_headers, mixed_body = _raw_asgi_call(
        app,
        method="POST",
        path="/echo",
        headers=[(b"Content-Type", b"application/json")],
        chunks=[b'{"v":"ok"}'],
    )
    assert (mixed_status, mixed_body) == (200, b'{"v":"ok"}')
    for pair in (
        [(b"Content-Type", b"application/json"), (b"content-type", b"text/plain")],
        [(b"Content-Type", b"text/plain"), (b"content-type", b"application/json")],
    ):
        conflict_status, _conflict_headers, _conflict_body = _raw_asgi_call(
            app, method="POST", path="/echo", headers=pair, chunks=[b'{"v":"ok"}']
        )
        assert conflict_status == 400

    trunc_status, _trunc_headers, _trunc_body = _raw_asgi_call(
        app,
        method="POST",
        path="/echo",
        headers=[(b"content-type", b"application/json"), (b"content-length", b"25")],
        chunks=[b'{"v":"ok"}'],
    )
    assert trunc_status == 400


# --- 4. json_get_app & create_file_map_app -------------------------------------


def test_json_get_app_sets_nosniff_and_rejects_nan() -> None:
    app = json_get_app({"ok": 1})
    with TestClient(app) as client:
        ok = client.get("/")
        not_modified = client.get("/", headers={"If-None-Match": ok.headers["etag"]})
        not_acceptable = client.get("/", headers={"Accept": "text/html"})
    assert ok.headers["x-content-type-options"] == "nosniff"
    assert not_modified.status_code == 304 and not_modified.headers["x-content-type-options"] == "nosniff"
    assert not_acceptable.status_code == 406 and not_acceptable.headers["x-content-type-options"] == "nosniff"

    nan_app = json_get_app(lambda: {"bad": float("nan")})
    with TestClient(nan_app, raise_server_exceptions=False) as client:
        assert client.get("/").status_code == 500

    with pytest.raises(ValueError, match="canonical"):
        json_get_app({"ok": 1}, path="/bad\npath")


def test_file_map_app_preopens_unreadable_file_before_streaming(tmp_path: Path) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("chmod 000 remains readable as root")
    secret = tmp_path / "secret.txt"
    secret.write_text("data", encoding="utf-8")
    secret.chmod(0)
    try:
        app = create_file_map_app({"/secret.txt": secret})
        with TestClient(app) as client:
            response = client.get("/secret.txt")
        assert response.status_code == 500
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.text == "Internal Server Error"
    finally:
        secret.chmod(0o600)


def test_fixed_path_constructors_refuse_route_parameters(tmp_path: Path) -> None:
    report = tmp_path / "report.json"
    report.write_text("{}", encoding="utf-8")
    for path in ("/report/{year}", "/report/{year:int}.json", "/a%20b"):
        with pytest.raises(ValueError, match="canonical"):
            create_file_map_app({path: report})
        with pytest.raises(ValueError, match="canonical"):
            json_get_app({}, path=path)


# --- 5. Outbound webhook framing, headers, timeouts, and URL checks ------------


class _StubTransport:
    def abort(self) -> None:
        pass


class _StubWriter:
    def __init__(self) -> None:
        self.transport = _StubTransport()

    def write(self, _data: bytes) -> None:
        pass

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        pass

    async def wait_closed(self) -> None:
        pass


async def _public_resolver(_target: _WebhookTarget, _timeout: float) -> tuple[_ResolvedAddress, ...]:
    return (_ResolvedAddress(socket.AF_INET, ("93.184.215.14", 443)),)


def _run_webhook_response(raw_response: bytes, *, feed_eof: bool = True) -> int:
    async def connector(
        _target: _WebhookTarget, _address: _ResolvedAddress, _timeout: float
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader = asyncio.StreamReader()
        reader.feed_data(raw_response)
        if feed_eof:
            reader.feed_eof()
        return reader, cast("asyncio.StreamWriter", _StubWriter())

    poster = PinnedHttpsJsonPoster(read_timeout=0.1, resolver=_public_resolver, connector=connector)
    return asyncio.run(poster("https://peer.example/cb", {}))


@pytest.mark.parametrize(
    ("raw", "pattern"),
    [
        (b"HTTP/1.1 100 Continue\r\n\r\n", "ended unexpectedly"),
        (b"HTTP/1.1 099 Bad\r\n\r\n", "status line"),
        (b"HTTP/1.1 600 Bad\r\n\r\n", "status line"),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Length: 2\r\n\r\n2\r\nok\r\n0\r\n\r\n", "framing"),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding : chunked\r\n\r\n0\r\n\r\n", "malformed HTTP headers"),
        (b"HTTP/1.1 200 OK\r\nX-A: 1\r\n obs-fold: 2\r\n\r\n", "malformed HTTP headers"),
        (b"HTTP/1.1 200 OK\r\nX-A: \x00bad\r\n\r\n", "malformed HTTP headers"),
        (b"HTTP/1.1 204 No Content\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n", "framing"),
        (b"HTTP/1.1 204 No Content\r\nContent-Length: 2\r\n\r\nok", "Content-Length"),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0\r\nBad Trailer: 1\r\n\r\n", "malformed HTTP headers"),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2;ext=\x00\r\nok\r\n0\r\n\r\n", "chunk framing"),
    ],
)
def test_webhook_rejects_smuggling_framing_and_invalid_headers(raw: bytes, pattern: str) -> None:
    with pytest.raises(WebhookTransportError, match=pattern):
        _run_webhook_response(raw)


def test_webhook_bodyless_204_and_304_do_not_wait_for_eof() -> None:
    assert _run_webhook_response(b"HTTP/1.1 204 No Content\r\n\r\n", feed_eof=False) == 204
    assert _run_webhook_response(b"HTTP/1.1 304 Not Modified\r\nContent-Length: 99\r\n\r\n", feed_eof=False) == 304


def test_webhook_skips_informational_responses_before_the_final_status() -> None:
    early = b"HTTP/1.1 103 Early Hints\r\nLink: </a>; rel=preload\r\n\r\n"
    cont = b"HTTP/1.1 100 Continue\r\n\r\n"
    assert _run_webhook_response(early + cont + b"HTTP/1.1 204 No Content\r\n\r\n", feed_eof=False) == 204
    final = b"HTTP/1.1 204 No Content\r\n\r\n"
    with pytest.raises(WebhookTransportError, match="ended unexpectedly"):
        _run_webhook_response(cont)
    # Each refusal has a valid final response after it, so none passes by reaching EOF.
    for response, pattern in (
        (b"HTTP/1.1 101 Switching Protocols\r\n\r\n" + final, "status line"),
        (b"HTTP/1.1 103 Early Hints\r\nContent-Length: 0\r\n\r\n" + final, "framing"),
        (b"HTTP/1.1 103 Early Hints\r\nTransfer-Encoding: chunked\r\n\r\n" + final, "framing"),
        # Each response stays far below 64 KiB; together they exceed the shared budget.
        ((b"HTTP/1.1 103 Early Hints\r\nX-Pad: " + b"a" * 1000 + b"\r\n\r\n") * 70 + final, "headers exceeded"),
    ):
        with pytest.raises(WebhookTransportError, match=pattern):
            _run_webhook_response(response, feed_eof=False)


def test_webhook_timeout_and_url_validation_guards() -> None:
    for bad_timeout in (float("nan"), float("inf"), True, False, 0, -1.0):
        with pytest.raises(ValueError, match="positive"):
            PinnedHttpsJsonPoster(connect_timeout=bad_timeout)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="response_body_limit"):
        PinnedHttpsJsonPoster(response_body_limit=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max_concurrency"):
        PinnedHttpsJsonPoster(max_concurrency=True)  # type: ignore[arg-type]
    with pytest.raises(WebhookTransportError, match="local host"):
        asyncio.run(_validate_callback_url("https://localhost/cb"))
    with pytest.raises(WebhookTransportError):
        _parse_callback_url("https://[not:ipv6:at:all:1:2:3:4:5]/cb", allow_private_addresses=True)


# --- 6. DSP data-plane pre-open before streaming -------------------------------


def test_dsp_data_plane_returns_json_500_for_unreadable_file(tmp_path: Path) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("chmod 000 remains readable as root")
    with DataHarness(directory=tmp_path) as harness:
        token = harness.token()
        harness.secret_transfer(token)
        credential = harness.credential()
        target = tmp_path / "secret.parquet"
        target.chmod(0)
        try:
            response = harness.pull(credential)
        finally:
            target.chmod(0o600)
    assert response.status_code == 500
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"error": "server_error", "error_description": "internal error"}


# --- 7. OPTIMADE Host header, config, partial_data, sources, execution, AST ----


def test_optimade_rejects_multiple_host_headers_even_when_wildcard_allowed() -> None:
    schema = served_schema({"structures": ["id", "type"]})
    adapter = BackendAdapter(
        store=FakeStore(),
        sources={"structures": (EntrySource(target="t", fields={}),)},
        schema=schema,
    )
    app = create_asgi_app(adapter, OptimadeConfig(allowed_hosts=("*",)))
    status, headers, body = _raw_asgi_call(
        app,
        path="/v1/info",
        headers=[(b"Host", b"localhost:8080"), (b"host", b"evil.example")],
    )
    assert status == 400
    assert headers["x-content-type-options"] == "nosniff"
    assert b"evil.example" not in body


def test_optimade_non_finite_provider_value_answers_a_json_api_500(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Row:
        sid = "nan-1"

    schema = served_schema({"structures": ["id", "type", "elements"]})
    fields: dict[str, Any] = {
        "type": lambda _row: "structures",
        "id": lambda row: row.sid,
        "elements": lambda _row: [math.nan],
    }
    adapter = BackendAdapter(
        store=FakeStore(rows_by_target={"t": [_Row()]}),
        sources={"structures": (EntrySource(target="t", fields=fields),)},
        schema=schema,
    )
    with TestClient(create_asgi_app(adapter, baseurl="http://testserver/"), base_url="http://testserver") as client:
        response = client.get("/structures/nan-1", params={"response_fields": "elements"})
    assert response.status_code == 500
    assert response.headers["content-type"].startswith("application/vnd.api+json")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.json()["errors"][0]["detail"] == "The response could not be serialized."

    # A circular value, and metadata that the error document itself cannot carry,
    # still answer a fixed JSON:API 500.
    circular: list[object] = []
    circular.append(circular)
    circular_adapter = BackendAdapter(
        store=FakeStore(rows_by_target={"t": [_Row()]}),
        sources={"structures": (EntrySource(target="t", fields={**fields, "elements": lambda _row: circular}),)},
        schema=schema,
    )
    bad_meta = OptimadeConfig(implementation={"version": math.nan})
    cases = [(circular_adapter, OptimadeConfig()), (adapter, bad_meta)]
    for served, config in cases:
        _assert_serialization_500(served, config)

    # Encoder recursion failures too. Deep nesting raises RecursionError on Python
    # 3.12-3.13 but not on 3.14, whose stack-based limit lets json.dumps produce an
    # indented document quadratic in the depth; so the failure is injected.
    original = optimade_asgi._json_format

    def recursing(response: object) -> str:
        if isinstance(response, dict) and "data" in response:
            raise RecursionError("maximum recursion depth exceeded")
        return original(response)

    monkeypatch.setattr(optimade_asgi, "_json_format", recursing)
    _assert_serialization_500(adapter, OptimadeConfig())


def _assert_serialization_500(adapter: BackendAdapter, config: OptimadeConfig) -> None:
    with TestClient(
        create_asgi_app(adapter, config, baseurl="http://testserver/"), base_url="http://testserver"
    ) as client:
        response = client.get("/structures/nan-1", params={"response_fields": "elements"})
    assert response.status_code == 500
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.json()["errors"][0]["detail"] == "The response could not be serialized."


def test_optimade_config_nan_and_partial_data_defenses() -> None:
    for bad_chunk in (0, -5, True):
        with pytest.raises(ValueError, match="partial_data_chunk_size"):
            OptimadeConfig(partial_data_chunk_size=bad_chunk)  # type: ignore[arg-type]
    for bad_delay in (-0.1, float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="request_delay"):
            OptimadeConfig(request_delay=bad_delay)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        _json_format({"bad": math.nan})

    overflow_decimal = decimal.Context(prec=320).create_decimal("1" + "0" * 309 + ".5")
    for bad_val in (float("nan"), float("inf"), overflow_decimal, Decimal("NaN")):
        with pytest.raises(TypeError):
            _present(bad_val, "energy")

    schema = served_schema({"structures": ["id", "type", "cartesian_site_positions"]})
    req = ValidatedRequest(
        endpoint="partial_data",
        endpoint_path="partial_data/structures/raw-alias/cartesian_site_positions",
        baseurl="http://testserver/v1/",
        representation="/partial_data/structures/raw-alias/cartesian_site_positions",
        version="1.3.0",
        query=ValidatedParameters(),
        partial_data_parts=("structures", "raw-alias", "cartesian_site_positions"),
        partial_data_offset=0,
    )

    # Empty dimensions -> 501; empty fetch slice before outer_length -> PARTIAL-DATA-END with canonical id.
    empty_dims = PartialValue(dimensions=(), fetch=lambda _s: [])
    with pytest.raises(OptimadeError) as exc501:
        generate_partial_data_reply(
            req,
            OptimadeConfig(),
            lambda *_a, **_kw: iter(
                [SimpleNamespace(values={"id": "canon-1", "cartesian_site_positions": empty_dims})]
            ),  # type: ignore[arg-type]
            schema,
        )
    assert exc501.value.response_code == 501

    short_fetch = PartialValue(
        dimensions=(PartialDimension(name="d", length=5, sliceable=True),),
        fetch=lambda _s: [],
    )
    short_rows = [SimpleNamespace(values={"id": "canon-1", "cartesian_site_positions": short_fetch})]
    # A row without its own id is an error: the request's alias is never echoed as the entry id.
    for missing in ({}, {"id": None}, {"id": ""}):
        with pytest.raises(OptimadeError) as no_id:
            generate_partial_data_reply(
                req,
                OptimadeConfig(),
                lambda *_a, missing=missing, **_kw: iter(
                    [SimpleNamespace(values={**missing, "cartesian_site_positions": short_fetch})]
                ),  # type: ignore[arg-type]
                schema,
            )
        assert no_id.value.response_code == 500
        assert "raw-alias" not in str(no_id.value)

    # A read that makes no progress before the declared end is an error, never an END marker.
    with pytest.raises(OptimadeError) as no_progress:
        generate_partial_data_reply(
            req,
            OptimadeConfig(partial_data_chunk_size=2),
            lambda *_a, **_kw: iter(short_rows),  # type: ignore[arg-type]
            schema,
        )
    assert no_progress.value.response_code == 500

    full_fetch = PartialValue(
        dimensions=(PartialDimension(name="d", length=2, sliceable=True),),
        fetch=lambda slices: [1.0, 2.0][slices[0]],
    )
    reply = generate_partial_data_reply(
        req,
        OptimadeConfig(partial_data_chunk_size=2),
        lambda *_a, **_kw: iter([SimpleNamespace(values={"id": "canon-1", "cartesian_site_positions": full_fetch})]),  # type: ignore[arg-type]
        schema,
    )
    assert reply.content is not None
    assert '"canon-1"' in reply.content
    assert "raw-alias" not in reply.content
    assert "PARTIAL-DATA-END" in reply.content


def test_store_results_blocks_private_and_callable_prefixed_attributes() -> None:
    class _Row:
        public_val = 42
        _secret = "hidden"

        def helper(self) -> str:
            return "callable"

    class _OneRowSearcher:
        offset = 0

        def results(self, **_kwargs: object) -> list[tuple[_Row]]:
            return [(_Row(),)]

    source = EntrySource(target="t", fields={"id": lambda _r: "1", "type": lambda _r: "structures"})
    results = StoreResults(
        pairs=[(source, _OneRowSearcher(), object())],  # type: ignore[list-item]
        response_fields=["id", "type", "_httk_public_val", "_httk__secret", "_httk___class__", "_httk_helper"],
        unknown_response_fields=[],
        limit=10,
        offset=0,
        total_count=1,
        recognized_prefixes=("_httk_",),
    )
    row = next(results)
    assert row.values["_httk_public_val"] == 42
    assert "public_val" not in row.values
    assert row.values["_httk__secret"] is None
    assert row.values["_httk___class__"] is None
    assert row.values["_httk_helper"] is None
    assert "_secret" not in row.values
    assert "__class__" not in row.values


def test_iterative_filter_walks_and_framed_property_error_identifier_guard() -> None:
    schema = served_schema({"structures": ["id", "type"]})
    deep: FilterAst = ("=", ("Identifier", "unknown_prop"), ("String", "x"))
    for _ in range(1500):
        deep = ("AND", ("=", ("Identifier", "id"), ("String", "1")), deep)

    _reject_hidden_filter_properties(deep, "structures", schema)
    assert unrecognized_filter_property(deep, "structures", schema) == "unknown_prop"

    # A correlated HAS keeps its identifiers in an untagged tuple; the first one is checked too.
    correlated = parse_optimade_filter('nosuch:elements HAS "Si":"x"')
    elements_schema = served_schema({"structures": ["id", "type", "elements"]})
    assert unrecognized_filter_property(correlated, "structures", elements_schema) == "nosuch"
    assert framed_property_error("Refused", "1digit").content == "Refused."

    err_bad = framed_property_error("Refused", "bad'quote<script>")
    assert err_bad.content == "Refused."
    err_ok = framed_property_error("Refused", "valid_prop.sub_1")
    assert err_ok.content == "Refused: 'valid_prop.sub_1'."


# --- 8. Combined files route & public_base_url ---------------------------------


def test_combined_files_sanitizes_download_name_and_preopens_unreadable_file(tmp_path: Path) -> None:
    assert _download_name("../../evil\r\n\x7fname.cif", "fallback.cif") == "evilname.cif"
    assert _download_name("..", "fallback.cif") == "fallback.cif"

    for bad_url in ("https://example.com/\x7f", "https://example.com\\path"):
        with pytest.raises(ValueError):
            _public_base_url(bad_url)

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return

    ws = tmp_path / "ws"
    ws.mkdir()
    secret = ws / "locked.txt"
    secret.write_bytes(b"hello")
    db_path = tmp_path / "store.sqlite"
    with SqliteStore(
        db_path,
        entry_records={FileEntry: FileRecord},
        entry_ids=EntryIdScheme("httk.test", "1"),
    ) as store:
        store.save(FileRecord(url="data/ws/locked.txt", name="../bad\x7fname.txt", size=5, sha256="a" * 64))

    with SqliteStore(db_path) as store:
        files_app = create_files_app(store, tmp_path)
        with TestClient(files_app) as client:
            ok = client.get("/ws/locked.txt")
            assert ok.status_code == 200
            assert 'filename="badname.txt"' in ok.headers["content-disposition"]
            secret.chmod(0)
            try:
                denied = client.get("/ws/locked.txt")
            finally:
                secret.chmod(0o600)
            assert denied.status_code == 404


# --- 9. Web legacy formatter, symlink containment, dotted functions, widgets ---


def test_legacy_formatter_raw_lookup_args_and_private_attribute_blocking() -> None:
    formatter = HttkTemplateFormatter()
    data = {"A&B": "<value>", "k": "ok"}
    assert formatter.format("{data:getitem:{key}}", data=data, key="A&B") == "&lt;value&gt;"
    assert formatter.format("{fn:call:{key}}", fn=lambda arg: f"[{arg}]", key="A&B") == "[A&amp;B]"
    assert formatter.format("{n:{fmt}}", n=7, fmt=">4") == "   7"
    assert formatter.format("{n:{w}.{p}f}", n=1.5, w=6, p=2) == "  1.50"
    # A value-built spec is a bounded standard spec: no huge widths, no custom __format__ grammar.
    assert formatter.format("{n:{fmt}}", n=7, fmt=">999") == " " * 998 + "7"
    assert formatter.format("{n:{fmt}}", n=7, fmt=">1000") == ""
    assert formatter.format("{n:{fmt}}", n=7, fmt=",n") == ""
    assert formatter.format("{n:{fmt}}", n=datetime.date(2026, 1, 2), fmt="%Y") == ""
    assert formatter.format("{n:%Y}", n=datetime.date(2026, 1, 2)) == "2026"

    class _SecretObj:
        public = "visible"
        _hidden = "TOP_SECRET"

    obj = _SecretObj()
    assert formatter.format("{obj.public}", obj=obj) == "visible"
    assert formatter.format("{obj._hidden}", obj=obj) == ""
    assert formatter.format("{obj.__class__}", obj=obj) == ""
    assert formatter.format("{obj:getattr:_hidden}", obj=obj) == ""
    assert formatter.format("{obj:getattr:__class__}", obj=obj) == ""
    assert formatter.format("{data:getitem:k.__class__:call}", data=data) == ""

    calls: list[str] = []

    class _Methods:
        def shown(self) -> str:
            calls.append("shown")
            return "SHOWN"

        def _danger(self) -> str:
            calls.append("_danger")
            return "DANGER"

    holder = {"m": _Methods()}
    assert formatter.format("{data:getitem:m.shown:call}", data=holder) == "SHOWN"
    assert formatter.format("{data:getitem:m._danger:call}", data=holder) == ""
    assert calls == ["shown"]


def test_suffixed_symlink_containment_and_dotted_function_stems(tmp_path: Path) -> None:
    outside_tpl = tmp_path / "outside.html.j2"
    outside_tpl.write_text("OUTSIDE_TPL", encoding="utf-8")
    outside_widget = tmp_path / "outside_widget.py"
    outside_widget.write_text("def render(ctx, **p):\n    return 'OUT'\n", encoding="utf-8")

    src = tmp_path / "site"
    for sub in ("content", "static", "templates", "widgets", "functions"):
        (src / sub).mkdir(parents=True)
    (src / "templates" / "leak.html.j2").symlink_to(outside_tpl)
    (src / "widgets" / "leak.py").symlink_to(outside_widget)
    (src / "functions" / "calc.py").write_text("def execute(global_data):\n    return 'WRONG'\n", encoding="utf-8")
    (src / "functions" / "calc.v2.py").write_text("def execute(global_data):\n    return 'RIGHT'\n", encoding="utf-8")

    jinja_engine = JinjaTemplateEngine(src / "templates")
    assert jinja_engine._resolve_template("leak") is None
    # Nested include/import/extends targets are contained too, not just the top-level name.
    (src / "templates" / "partials").mkdir()
    (src / "templates" / "partials" / "leak.html").symlink_to(outside_tpl)
    (src / "templates" / "page.html.j2").write_text("[{% include 'partials/leak.html' %}]", encoding="utf-8")
    (src / "templates" / "partials" / "ok.html").write_text("OK_PARTIAL", encoding="utf-8")
    (src / "templates" / "good.html.j2").write_text("[{% include 'partials/ok.html' %}]", encoding="utf-8")
    with pytest.raises(TemplateNotFound):
        jinja_engine.render(
            TemplateRenderInput(content_html="", template_name="page", base_template_name=None, context={})
        )
    assert (
        jinja_engine.render(
            TemplateRenderInput(content_html="", template_name="good", base_template_name=None, context={})
        )
        == "[OK_PARTIAL]"
    )

    engine = SiteEngine(SiteConfig.from_srcdir(src))
    runtime = TableRuntime(engine=engine)
    assert runtime._row_template_path("leak") is None
    (src / "templates" / "partials" / "row.html.j2").write_text("<tr></tr>", encoding="utf-8")
    assert runtime._row_template_path("partials/row") == src / "templates" / "partials" / "row.html.j2"
    runtime._validate_row_template("partials/row")
    # An outward link named like the template is not rescued by its suffixed sibling.
    (src / "templates" / "linked").symlink_to(outside_tpl)
    (src / "templates" / "linked.html.j2").write_text("<tr></tr>", encoding="utf-8")
    assert runtime._row_template_path("linked") is None
    assert engine.template_engine.render_fragment(template_name="linked", context={}) is None
    # Publishing a page whose template includes the outward partial fails closed.
    (src / "content" / "index.md").write_text("---\ntemplate: page\n---\nHi", encoding="utf-8")
    with pytest.raises(TemplateNotFound):
        publish_site(engine=engine, outdir=tmp_path / "published")
    assert not (tmp_path / "published" / "index.html").exists()
    for bad in ("partials\\row", "../site/templates/partials/row"):
        with pytest.raises(TableProtocolError):
            runtime._validate_row_template(bad)

    loader = SiteWidgetLoader(src / "widgets")
    assert loader.available() == []
    with pytest.raises(ValueError, match="escapes"):
        loader.resolve("site.leak")

    fn_handler = PythonFunctionHandler(src / "functions")
    assert fn_handler.execute(function_name="calc.v2", params={}, global_data={}) == "RIGHT"
    with pytest.raises(ValueError, match="backslashes"):
        fn_handler.execute(function_name="sub\\calc", params={}, global_data={})


def test_symlinked_srcdir_listdir_and_content_symlink_publish_skip(tmp_path: Path) -> None:
    outside_md = tmp_path / "outside.md"
    outside_md.write_text("# Secret", encoding="utf-8")

    # The content directory itself is a link, so containment is checked against its resolved target.
    real_content = tmp_path / "real_content"
    (real_content / "posts").mkdir(parents=True)
    (real_content / "posts" / "ok.md").write_text("OK", encoding="utf-8")
    (real_content / "posts" / "escape.md").symlink_to(outside_md)
    (real_content / "index.md").write_text("---\ntemplate: default\n---\nHello", encoding="utf-8")

    linked_site = tmp_path / "linked_site"
    (linked_site / "static").mkdir(parents=True)
    (linked_site / "templates").mkdir()
    (linked_site / "content").symlink_to(real_content, target_is_directory=True)
    (linked_site / "templates" / "default.html.j2").write_text(
        "{% for item in listdir('posts', '.md') %}[{{ item }}]{% endfor %}{{ content }}",
        encoding="utf-8",
    )

    engine = SiteEngine(SiteConfig.from_srcdir(linked_site))
    rendered = engine.render("index").body.decode("utf-8")
    assert "[posts/ok.md]" in rendered
    assert "escape.md" not in rendered

    assert _content_routes(engine.config.content_dir) == ["index", "posts/ok"]

    outdir = tmp_path / "published"
    report = publish_site(engine=engine, outdir=outdir)
    assert any("Skipped content file" in warning for warning in report.warnings)
    assert (outdir / "posts" / "ok.html").is_file()
    assert not (outdir / "posts" / "escape.html").exists()


def _widget_ctx(relbaseurl: object) -> WidgetContext:
    return WidgetContext(
        route="r",
        render_mode="serve",
        widget_id="w1",
        query={},
        postvars={},
        page={"relbaseurl": relbaseurl},
        source_path=Path("index.md"),
        url_for=lambda x: x,
        absolute_url_for=lambda x: x,
    )


def test_widget_internal_root_and_url_validators() -> None:
    for good, expected in ((".", "./_httk/serve"), ("..", "../_httk/serve"), ("../..", "../../_httk/serve")):
        ctx = _widget_ctx(good)
        assert TableRuntime._internal_root(ctx) == expected
        assert optimade_internal_root(ctx) == expected

    for bad in ("", "/", '"><script>', "https://evil.example", "sub/dir", "../other"):
        bad_ctx = _widget_ctx(bad)
        with pytest.raises(TableProtocolError):
            TableRuntime._internal_root(bad_ctx)
        with pytest.raises(ValueError):
            optimade_internal_root(bad_ctx)

    for bad_help in ("http://:80/x", "http://example.com:/x", "http://example.com:99999/x"):
        with pytest.raises(OptimadeTableProtocolError):
            _advanced_filter_help_url(bad_help)

    for bad_link in (
        "http://:80/x",
        "http://example.com:/x",
        "http://example.com:99999/x",
        "https://example.com/a b",
        "https://example.com/a\\b",
        "https://example.com/\x7f",
    ):
        assert _link(bad_link) is None
    assert _link("https://example.com:8443/spec") == "https://example.com:8443/spec"
