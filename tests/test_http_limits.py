"""Request size, nesting and strict-JSON limits of the shared OpenAPI adapter."""

import asyncio
import json
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

import pytest
from starlette.responses import JSONResponse, Response
from starlette.testclient import TestClient

from httk.serve.http import DEFAULT_HTTP_LIMITS, HttpLimits, RequestBoundary, resolve_limits
from httk.serve.http.openapi import (
    OpenAPIContractError,
    OpenAPIRequest,
    OpenAPIRequestError,
    OpenAPIResponse,
    OpenAPISchemaRegistry,
    create_openapi_app,
    parse_openapi_operations,
)
from httk.serve.http.openapi.app import _SURROGATE_ESCAPE

SCHEMAS = (
    {"$id": "https://example.test/any", "type": ["object", "array"]},
    {
        "$id": "https://example.test/error",
        "type": "object",
        "required": ["detail"],
        "properties": {"detail": {"type": "string"}},
        "additionalProperties": False,
    },
    {"$id": "https://example.test/ok", "type": "object"},
)

TOO_LARGE = "request body exceeds the size limit"
INCOMPLETE = "request body was not received completely"
NOT_JSON = "request body must be valid UTF-8 JSON"
TOO_DEEP = "request body nests deeper than the limit"
NON_FINITE = "request body must not contain non-finite numbers"
SURROGATE = "request body must not contain unpaired surrogates"
BAD_LENGTH = "Content-Length must be a decimal byte count"


def _contract() -> dict[str, Any]:
    """Return a contract with one body operation and one bodyless operation."""
    error = {"application/json": {"schema": {"$ref": "https://example.test/error"}}}
    return {
        "openapi": "3.1.0",
        "paths": {
            "/echo": {
                "post": {
                    "operationId": "echo",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"$ref": "https://example.test/any"}}},
                    },
                    "responses": {
                        "200": {
                            "description": "OK",
                            "content": {"application/json": {"schema": {"$ref": "https://example.test/ok"}}},
                        },
                        "400": {"description": "Bad request", "content": error},
                        "413": {"description": "Too large", "content": error},
                    },
                }
            },
            "/empty": {
                "post": {
                    "operationId": "empty",
                    "responses": {"204": {"description": "No content"}},
                }
            },
        },
    }


def _error_response(error: OpenAPIRequestError) -> OpenAPIResponse:
    """Answer an adapter request error with its suggested status and fixed detail."""
    return OpenAPIResponse(error.status, {"detail": error.detail})


def _boundary_response(_path: str, status: int, reason: str) -> Response:
    """Answer a request the boundary refuses in the same format as an adapter request error."""
    return JSONResponse({"detail": reason}, status_code=status)


def _app(limits: HttpLimits | None = None) -> Any:
    """Build the test application with optional limits."""
    return create_openapi_app(
        _contract(),
        {
            "echo": lambda body: OpenAPIResponse(200, {"kind": type(body).__name__}),
            "empty": lambda: OpenAPIResponse(204),
        },
        schemas=OpenAPISchemaRegistry(SCHEMAS),
        request_error_handler=_error_response,
        limits=limits,
        boundary_error_response=_boundary_response,
    )


class _Exchange:
    """Drive one raw ASGI HTTP request and record what the application did.

    :param chunks: Body chunks delivered by ``receive`` in order.
    :param disconnect: Whether ``receive`` reports a disconnect after the chunks
        instead of ending the body.
    """

    def __init__(self, chunks: list[bytes], *, disconnect: bool = False) -> None:
        self.chunks = chunks
        self.disconnect = disconnect
        self.receives = 0
        self.messages: list[dict[str, Any]] = []

    async def receive(self) -> dict[str, Any]:
        """Deliver the next body chunk, the end of the body, or a disconnect."""
        index = self.receives
        self.receives += 1
        if index < len(self.chunks):
            last = index == len(self.chunks) - 1 and not self.disconnect
            return {"type": "http.request", "body": self.chunks[index], "more_body": not last}
        if self.disconnect:
            return {"type": "http.disconnect"}
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def send(self, message: dict[str, Any]) -> None:
        """Record one response message."""
        self.messages.append(message)

    def run(self, app: Any, path: str, headers: list[tuple[bytes, bytes]]) -> tuple[int, dict[str, Any]]:
        """Send one POST through the application and return its status and JSON body."""
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "root_path": "",
            "query_string": b"",
            "headers": headers,
            "server": ("testserver", 80),
            "client": ("testclient", 50000),
        }
        asyncio.run(app(scope, self.receive, self.send))
        if not self.messages:
            return 0, {}
        start = next(message for message in self.messages if message["type"] == "http.response.start")
        body = b"".join(
            message.get("body", b"") for message in self.messages if message["type"] == "http.response.body"
        )
        return start["status"], json.loads(body) if body else {}


JSON = (b"content-type", b"application/json")


def test_default_limits_are_generous_and_read_only() -> None:
    """The defaults are pinned and cannot be altered through the exported mapping."""
    assert dict(DEFAULT_HTTP_LIMITS) == {"request_body_bytes": 16 * 1024 * 1024, "json_depth": 256}
    with pytest.raises(TypeError):
        DEFAULT_HTTP_LIMITS["json_depth"] = 1  # type: ignore[index]


def test_resolve_limits_merges_onto_defaults_read_only() -> None:
    """Supplied keys override the defaults, the rest keep them, and the result is read-only."""
    assert resolve_limits(None, DEFAULT_HTTP_LIMITS) == DEFAULT_HTTP_LIMITS
    resolved = resolve_limits({"json_depth": 8}, DEFAULT_HTTP_LIMITS)
    assert isinstance(resolved, MappingProxyType)
    assert dict(resolved) == {"request_body_bytes": 16 * 1024 * 1024, "json_depth": 8}
    supplied: dict[str, int] = {"request_body_bytes": 10}
    resolved = resolve_limits(supplied, DEFAULT_HTTP_LIMITS)
    supplied["request_body_bytes"] = 20
    assert resolved["request_body_bytes"] == 10


def test_resolve_limits_is_generic_over_a_superset_of_defaults() -> None:
    """A protocol package can resolve its own larger structure with the same rules."""
    defaults: Mapping[str, int] = {**DEFAULT_HTTP_LIMITS, "identifier_length": 1024}
    resolved = resolve_limits({"identifier_length": 64, "json_depth": 4}, defaults)
    assert dict(resolved) == {"request_body_bytes": 16 * 1024 * 1024, "json_depth": 4, "identifier_length": 64}
    with pytest.raises(ValueError, match="unknown limit"):
        resolve_limits({"identifier_length": 64}, DEFAULT_HTTP_LIMITS)


@pytest.mark.parametrize(
    ("limits", "error"),
    [
        ({"request_body_byte": 1}, ValueError),
        ({"json_depth": True}, TypeError),
        ({"json_depth": False}, TypeError),
        ({"json_depth": 4.0}, TypeError),
        ({"json_depth": "4"}, TypeError),
        ({"json_depth": None}, TypeError),
        ({"json_depth": 0}, ValueError),
        ({"request_body_bytes": -1}, ValueError),
        ([("json_depth", 4)], TypeError),
    ],
)
def test_resolve_limits_rejects_unknown_keys_and_non_positive_or_non_int_values(
    limits: object, error: type[Exception]
) -> None:
    """Unknown keys, booleans, other non-``int`` values and non-positive values are refused."""
    with pytest.raises(error):
        resolve_limits(limits, DEFAULT_HTTP_LIMITS)  # type: ignore[arg-type]
    with pytest.raises(error):
        _app(limits)  # type: ignore[arg-type]


def test_request_error_status_defaults_to_400() -> None:
    """Existing callers constructing request errors keep the ``400`` status."""
    operation = parse_openapi_operations(_contract())[0]
    request = OpenAPIRequest(operation, {}, {}, {})
    assert OpenAPIRequestError(operation, "fixed", request).status == 400
    assert OpenAPIRequestError(operation, "fixed", request, status=413).status == 413


def test_body_within_the_limit_is_accepted_and_one_byte_more_is_413() -> None:
    """The limit is inclusive and a declared oversize body answers ``413`` with fixed text."""
    app = _app({"request_body_bytes": 16})
    exact = b'{"a":"' + b"x" * 8 + b'"}'
    assert len(exact) == 16
    with TestClient(app) as client:
        accepted = client.post("/echo", content=exact, headers={"Content-Type": "application/json"})
        rejected = client.post("/echo", content=exact + b" ", headers={"Content-Type": "application/json"})
    assert (accepted.status_code, accepted.json()) == (200, {"kind": "dict"})
    assert (rejected.status_code, rejected.json()) == (413, {"detail": TOO_LARGE})


def test_declared_oversize_content_length_is_413_before_reading() -> None:
    """A ``Content-Length`` over the limit is refused without consuming the body."""
    exchange = _Exchange([b"{}"])
    status, body = exchange.run(_app({"request_body_bytes": 64}), "/echo", [JSON, (b"content-length", b"65")])
    assert (status, body) == (413, {"detail": TOO_LARGE})
    assert exchange.receives == 0


def test_chunked_oversize_body_is_413_and_reading_stops_at_the_limit() -> None:
    """Without ``Content-Length``, the running count stops reading as soon as it exceeds the limit."""
    exchange = _Exchange([b"[" + b" " * 31] + [b" " * 32] * 9)
    status, body = exchange.run(_app({"request_body_bytes": 64}), "/echo", [JSON])
    assert (status, body) == (413, {"detail": TOO_LARGE})
    assert exchange.receives == 3


def test_chunked_body_within_the_limit_is_parsed() -> None:
    """A body split over several messages is reassembled in order."""
    exchange = _Exchange([b'{"a"', b':[1,', b"2]}"])
    status, body = exchange.run(_app({"request_body_bytes": 64}), "/echo", [JSON])
    assert (status, body) == (200, {"kind": "dict"})


@pytest.mark.parametrize(
    "value",
    [b"abc", b"-1", b"+2", b"1_0", b"0x2", b"2.0", b"1e1", "\u0662".encode(), b"2, 2", b"", b"1" * 21],
)
def test_malformed_content_length_is_400(value: bytes) -> None:
    """``Content-Length`` must be decimal digits only; anything else is refused without reading."""
    exchange = _Exchange([b"{}"])
    status, body = exchange.run(_app(), "/echo", [JSON, (b"content-length", value)])
    assert (status, body) == (400, {"detail": BAD_LENGTH})
    assert exchange.receives == 0


def test_repeated_content_length_lines_are_400() -> None:
    """Two field lines combine into a list value, which is not a byte count."""
    exchange = _Exchange([b"{}"])
    status, body = exchange.run(_app(), "/echo", [JSON, (b"content-length", b"2"), (b"content-length", b"2")])
    assert (status, body) == (400, {"detail": BAD_LENGTH})


def test_disconnect_mid_body_sends_nothing_and_raises_nothing() -> None:
    """A client that goes away while sending its body is sent nothing, and the application does not fail."""
    exchange = _Exchange([b'{"a":'], disconnect=True)
    assert exchange.run(_app(), "/echo", [JSON]) == (0, {})
    assert exchange.messages == []


def test_disconnect_mid_body_is_a_fixed_400_for_the_request_error_handler() -> None:
    """Without the boundary, the adapter itself reports an incomplete body as a request error, not a 500."""
    app = _app()
    app.user_middleware = [middleware for middleware in app.user_middleware if middleware.cls is not RequestBoundary]
    exchange = _Exchange([b'{"a":'], disconnect=True)
    status, body = exchange.run(app, "/echo", [JSON])
    assert (status, body) == (400, {"detail": INCOMPLETE})


def test_bodyless_operation_never_reads_the_body() -> None:
    """An operation without a request body contract answers without calling ``receive``."""
    exchange = _Exchange([b"x" * 100])
    status, _body = exchange.run(_app({"request_body_bytes": 100}), "/empty", [JSON, (b"content-length", b"100")])
    assert status == 204
    assert exchange.receives == 0


def test_the_boundary_refuses_a_declared_length_on_every_route_before_routing() -> None:
    """The request boundary applies to a bodyless operation and to an unrouted path alike, unread."""
    for path in ("/empty", "/nowhere"):
        exchange = _Exchange([b"x" * 100])
        status, body = exchange.run(_app({"request_body_bytes": 1}), path, [(b"content-length", b"100")])
        assert (status, body) == (413, {"detail": TOO_LARGE}), path
        exchange = _Exchange([b"{}"])
        status, body = exchange.run(_app(), path, [(b"content-length", b"1x")])
        assert (status, body) == (400, {"detail": BAD_LENGTH}), path
        assert exchange.receives == 0


def test_the_boundary_answers_in_plain_text_without_an_error_format() -> None:
    """Without ``boundary_error_response``, the boundary's answers are fixed plain text."""
    app = create_openapi_app(
        _contract(),
        {"echo": lambda body: OpenAPIResponse(200, {}), "empty": lambda: OpenAPIResponse(204)},
        schemas=OpenAPISchemaRegistry(SCHEMAS),
        request_error_handler=_error_response,
        limits={"request_body_bytes": 4},
    )
    with TestClient(app) as client:
        large = client.post("/echo", content=b'{"a": 1}', headers={"Content-Type": "application/json"})
        malformed = client.post("/empty", headers={"Content-Length": "+0"})
        control = client.post("/echo%0A")
    assert (large.status_code, large.headers["content-type"], large.text) == (
        413,
        "text/plain; charset=utf-8",
        "Content Too Large",
    )
    assert (malformed.status_code, malformed.text) == (400, "Bad Request")
    assert (control.status_code, control.text) == (404, "Not Found")
    with pytest.raises(TypeError, match="boundary_error_response"):
        create_openapi_app(
            _contract(),
            {"echo": lambda body: OpenAPIResponse(200, {}), "empty": lambda: OpenAPIResponse(204)},
            schemas=OpenAPISchemaRegistry(SCHEMAS),
            request_error_handler=_error_response,
            boundary_error_response="plain",  # type: ignore[arg-type]
        )


def test_wrong_content_type_is_400_without_reading() -> None:
    """The media type is checked before any body byte is read."""
    exchange = _Exchange([b"{}"])
    status, body = exchange.run(_app(), "/echo", [(b"content-type", b"text/plain")])
    assert (status, body) == (400, {"detail": "Content-Type must be application/json"})
    assert exchange.receives == 0


def _post(content: bytes | str, limits: HttpLimits | None = None) -> tuple[int, dict[str, Any]]:
    """POST raw JSON text to the body operation and return the status and document."""
    data = content.encode("utf-8") if isinstance(content, str) else content
    with TestClient(_app(limits)) as client:
        response = client.post("/echo", content=data, headers={"Content-Type": "application/json"})
    return response.status_code, response.json()


def test_nesting_up_to_the_limit_is_accepted_and_deeper_is_400() -> None:
    """Depth counts container levels, with the top-level container at depth 1."""
    assert _post('{"a":{"b":[{}]}}', {"json_depth": 4}) == (200, {"kind": "dict"})
    assert _post('{"a":{"b":[{"c":1}]}}', {"json_depth": 4}) == (200, {"kind": "dict"})
    assert _post('{"a":{"b":[{"c":[]}]}}', {"json_depth": 4}) == (400, {"detail": TOO_DEEP})
    assert _post("[[[[[]]]]]", {"json_depth": 4}) == (400, {"detail": TOO_DEEP})
    assert _post("[[[[]]]]", {"json_depth": 4}) == (200, {"kind": "list"})


def test_default_depth_limit_applies_below_the_interpreter_recursion_limit() -> None:
    """A document the parser accepts is still refused once it nests deeper than the default."""
    depth = DEFAULT_HTTP_LIMITS["json_depth"]
    assert _post("[" * depth + "]" * depth) == (200, {"kind": "list"})
    assert _post("[" * (depth + 1) + "]" * (depth + 1)) == (400, {"detail": TOO_DEEP})


def test_depth_100000_is_a_400_not_a_500() -> None:
    """The parser's own recursion failure is a request error."""
    for text in ("[" * 100_000 + "]" * 100_000, '{"a":' * 100_000 + "1" + "}" * 100_000):
        assert _post(text) == (400, {"detail": TOO_DEEP})


@pytest.mark.parametrize("text", ["[1e400]", '{"a":-1e400}', "[NaN]", '{"a":Infinity}', "[-Infinity]"])
def test_non_finite_numbers_are_400(text: str) -> None:
    """Literals Python accepts and decimals overflowing to infinity are refused."""
    assert _post(text) == (400, {"detail": NON_FINITE})


def test_large_finite_numbers_are_accepted() -> None:
    """Only overflow is refused, not large finite values or big integers."""
    assert _post("[1.7e308, -1.7e308, 1e-400, 123456789012345678901234567890]") == (200, {"kind": "list"})


@pytest.mark.parametrize(
    "text",
    [r'["\udc00"]', r'{"\udc00":1}', r'{"a":[{"b":"x\ud800"}]}', r'{"a":{"\udfffA":null}}'],
)
def test_lone_surrogates_in_values_and_keys_are_400(text: str) -> None:
    """A lone surrogate escape anywhere, keys included, is refused."""
    assert _post(text) == (400, {"detail": SURROGATE})


def test_paired_surrogate_escapes_are_accepted() -> None:
    """A valid surrogate pair decodes to one character and is accepted."""
    assert _post(r'{"😀":"😀"}') == (200, {"kind": "dict"})


@pytest.mark.parametrize("content", [b"\xff{}", b'{"a":"\xc3"}', b'{"a":', b"", b"\xef\xbb\xbf{}"])
def test_invalid_utf8_and_json_are_400(content: bytes) -> None:
    """Undecodable bytes, malformed JSON, an empty body and a byte-order mark are refused."""
    assert _post(content) == (400, {"detail": NOT_JSON})


def test_an_undeclared_error_status_is_still_a_contract_error() -> None:
    """The adapter never answers with a status the operation does not declare; declaring 400 is the fix."""
    contract = _contract()
    del contract["paths"]["/echo"]["post"]["responses"]["400"]
    app = create_openapi_app(
        contract,
        {"echo": lambda body: OpenAPIResponse(200, {}), "empty": lambda: OpenAPIResponse(204)},
        schemas=OpenAPISchemaRegistry(SCHEMAS),
        request_error_handler=_error_response,
    )
    with TestClient(app) as client, pytest.raises(OpenAPIContractError, match="does not declare 400"):
        client.post("/echo", content=b"{", headers={"Content-Type": "application/json"})


def test_lone_surrogates_reach_a_strictly_decoded_body_only_as_escapes() -> None:
    """Encoded surrogates fail UTF-8 decoding, so the escape pattern gates the surrogate check soundly."""
    for code in (0xD800, 0xDBFF, 0xDC00, 0xDFFF):
        encoded = chr(code).encode("utf-8", "surrogatepass")
        assert _post(b'["' + encoded + b'"]') == (400, {"detail": NOT_JSON})
        for escape in (f"\\u{code:04x}", f"\\u{code:04X}"):
            assert _SURROGATE_ESCAPE.search(escape)
            assert _post(f'["{escape}"]') == (400, {"detail": SURROGATE})
    for escape in ("\\ud7ff", "\\ue000", "\\u0041", "\\uc800"):
        assert _SURROGATE_ESCAPE.search(escape) is None
    assert _SURROGATE_ESCAPE.search('"\\\\ud800"')  # an escaped backslash only costs the slower check
    assert _post('["\\\\ud800"]') == (200, {"kind": "list"})
    assert _post('{"a":["\\ud7ff","\\ue000"]}') == (200, {"kind": "dict"})


@pytest.mark.parametrize(
    ("text", "depth"),
    [
        ("[" + ",".join(["1"] * 20) + ',[{"a":[]}]]', 4),
        ('{"k":' + "[" * 3 + "]" * 3 + "," + ",".join(f'"x{i}":1' for i in range(20)) + "}", 4),
        ("[" + ",".join(["[]"] * 20) + "]", 2),
        ('[1,[{"a":[]}]]', 4),
        ("[[]]", 2),
    ],
)
def test_depth_is_counted_in_large_and_small_containers_alike(text: str, depth: int) -> None:
    """Both the classified (large) and direct (small) container scans count empty containers too."""
    assert _post(text, {"json_depth": depth})[0] == 200
    assert _post(text, {"json_depth": depth - 1}) == (400, {"detail": TOO_DEEP})
