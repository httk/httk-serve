"""No response of the shared HTTP constructors carries a value taken from the request.

Every case sends distinct alphanumeric markers in the path, query, headers and
body, asserts the expected status (so a transport failure cannot pass), and
searches every header and the body, case-insensitively, for each marker, its
random suffix, and their percent-encoded and ``\\uXXXX``-escaped forms. A
positive control proves the search detects an echo. The status line is not
inspected as sent: the client reports only the status code and derives the
reason phrase from it, so the response's own reason phrase is never seen here.
"""

import asyncio
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from starlette.types import Receive, Scope, Send

from httk.serve import ASGIAppMount, compose_asgi_apps
from httk.serve.http import HttpLimits, create_file_map_app, json_get_app
from httk.serve.http.openapi import (
    OpenAPIContractError,
    OpenAPIRequestError,
    OpenAPIResponse,
    OpenAPISchemaRegistry,
    create_openapi_app,
)

SCHEMAS = (
    {
        "$id": "https://example.test/request",
        "type": "object",
        "required": ["value"],
        "properties": {
            "value": {"type": "string", "maxLength": 64},
            "kind": {"enum": ["a", "b"]},
            "code": {"type": "string", "pattern": "^[a-z]+$"},
            "nested": {
                "type": "object",
                "properties": {"inner": {"type": "string"}},
                "additionalProperties": False,
            },
        },
        "additionalProperties": False,
    },
    {"$id": "https://example.test/ok", "type": "object"},
    {
        "$id": "https://example.test/error",
        "type": "object",
        "required": ["detail"],
        "properties": {"detail": {"type": "string"}},
        "additionalProperties": False,
    },
)


def _contract() -> dict[str, Any]:
    """Return a contract with path, query and header parameters and a body schema."""
    ok = {"description": "OK", "content": {"application/json": {"schema": {"$ref": "https://example.test/ok"}}}}
    error = {"application/json": {"schema": {"$ref": "https://example.test/error"}}}
    return {
        "openapi": "3.1.0",
        "paths": {
            "/items/{item}": {
                "post": {
                    "operationId": "item",
                    "parameters": [
                        {"name": "item", "in": "path", "required": True, "schema": {"type": "string"}},
                        {
                            "name": "mode",
                            "in": "query",
                            "required": True,
                            "schema": {"type": "string", "enum": ["full", "brief"]},
                        },
                        {"name": "view", "in": "query", "schema": {"type": "string"}},
                        {"name": "X-Mode", "in": "header", "required": True, "schema": {"type": "string"}},
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"$ref": "https://example.test/request"}}},
                    },
                    "responses": {
                        "200": ok,
                        "400": {"description": "Bad request", "content": error},
                        "413": {"description": "Too large", "content": error},
                    },
                }
            },
            "/plain/{name}": {
                "get": {
                    "operationId": "plain",
                    "parameters": [{"name": "name", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": ok},
                }
            },
            "/explode/{name}": {
                "get": {
                    "operationId": "explode",
                    "parameters": [{"name": "name", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": ok},
                }
            },
            "/invalid/{name}": {
                "get": {
                    "operationId": "invalid",
                    "parameters": [{"name": "name", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": ok},
                }
            },
        },
    }


def _explode(name: str) -> OpenAPIResponse:
    """Fail with an exception whose message carries the request's path parameter."""
    raise RuntimeError(f"handler failed for {name}")


def _error_response(error: OpenAPIRequestError) -> OpenAPIResponse:
    """Answer an adapter request error with its status and its detail, which must be fixed text."""
    return OpenAPIResponse(error.status, {"detail": error.detail})


def _openapi_app(*, echo: bool = False, limits: HttpLimits | None = None) -> Starlette:
    """Build the test OpenAPI application; ``echo`` makes ``plain`` echo its path parameter."""
    return create_openapi_app(
        _contract(),
        {
            "item": lambda item, mode, x_mode, body, view=None: OpenAPIResponse(200, {"ok": True}),
            "plain": lambda name: OpenAPIResponse(200, {"name": name} if echo else {"ok": True}),
            "explode": _explode,
            "invalid": lambda name: OpenAPIResponse(200, [name]),
        },
        schemas=OpenAPISchemaRegistry(SCHEMAS),
        request_error_handler=_error_response,
        limits=limits,
    )


@dataclass(frozen=True)
class _Seen:
    """Everything a client receives: the status line, every header and the body."""

    status_line: str
    headers: tuple[tuple[str, str], ...]
    body: bytes

    @classmethod
    def of(cls, response: httpx.Response) -> "_Seen":
        """Capture a client response."""
        return cls(
            f"HTTP/1.1 {response.status_code} {response.reason_phrase}",
            tuple(response.headers.multi_items()),
            response.content,
        )


class _Markers:
    """Hand out one alphanumeric marker per input slot, each with a distinct random suffix."""

    def __init__(self) -> None:
        self.issued: list[str] = []

    def __call__(self, slot: str) -> str:
        assert slot.isalnum()
        marker = f"Mk{slot}{secrets.token_hex(8)}"
        self.issued.append(marker)
        return marker


def _forms(marker: str) -> Iterator[str]:
    """Yield the marker and its random suffix, each plain, percent-encoded and ``\\u``-escaped."""
    for text in (marker, marker[-16:]):
        yield text
        yield "".join(f"%{byte:02x}" for byte in text.encode("ascii"))
        yield "".join(f"\\u{ord(character):04x}" for character in text)


def _echoed(seen: _Seen, marker: str) -> bool:
    """Report whether any form of ``marker`` appears anywhere in a response, ignoring case."""
    haystack = "\n".join(
        (seen.status_line, *(f"{name}: {value}" for name, value in seen.headers), seen.body.decode("latin-1"))
    ).lower()
    return any(form.lower() in haystack for form in _forms(marker))


def _check(client: TestClient, markers: _Markers, expected: int, method: str, url: str, **kwargs: Any) -> None:
    """Send one request, require its status, and require that no issued marker comes back."""
    response = client.request(method, url, **kwargs)
    assert response.status_code == expected, (method, url, response.status_code, response.text)
    seen = _Seen.of(response)
    for marker in markers.issued:
        assert not _echoed(seen, marker), (method, url, marker, seen)
    markers.issued.clear()


def _encoded(text: str) -> str:
    """Percent-encode every character of a path segment."""
    return "".join(f"%{byte:02X}" for byte in text.encode("utf-8"))


def test_the_search_detects_an_echo_in_every_form_and_place() -> None:
    """Positive control: the same search flags plain, suffix, percent-encoded and escaped echoes."""
    marker = _Markers()("control")
    suffix = marker[-16:]
    encoded = _encoded(marker)
    escaped = "".join(f"\\u{ord(character):04X}" for character in marker)
    assert not _echoed(_Seen("HTTP/1.1 200 OK", (("x", "y"),), b"{}"), marker)
    assert _echoed(_Seen(f"HTTP/1.1 400 {marker}", (), b""), marker)
    assert _echoed(_Seen("HTTP/1.1 200 OK", (("location", f"/{encoded.lower()}"),), b""), marker)
    assert _echoed(_Seen("HTTP/1.1 200 OK", (), f'{{"a":"{escaped}"}}'.encode()), marker)
    assert _echoed(_Seen("HTTP/1.1 200 OK", (), f"…{suffix.upper()}…".encode()), marker)


def test_the_harness_detects_a_deliberately_echoing_handler() -> None:
    """Positive control through the real request path: an echoing stub handler is caught."""
    markers = _Markers()
    with TestClient(_openapi_app(echo=True)) as client:
        marker = markers("path")
        response = client.get(f"/plain/{marker}")
    assert response.status_code == 200
    assert _echoed(_Seen.of(response), marker)


def test_openapi_adapter_responses_never_echo_the_request() -> None:
    """Every adapter-generated error and a successful response carry only server text."""
    m = _Markers()
    good = {"value": "ok"}
    with TestClient(_openapi_app(), follow_redirects=False) as client:
        _check(client, m, 404, "GET", f"/nope/{m('path')}")
        _check(client, m, 404, "GET", f"/nope/{_encoded(m('pathenc'))}")
        _check(client, m, 404, "GET", f"/plain/{m('newline')}%0A")
        _check(client, m, 404, "GET", f"/plain/{m('nul')}%00")
        _check(client, m, 404, "POST", f"/items/{m('item')}%0A?mode=full", json=good, headers={"X-Mode": "x"})
        _check(client, m, 404, "GET", f"/plain/{m('mid')}%0A{m('tail')}")
        _check(client, m, 404, "GET", f"/plain/{m('slash')}/", headers={"Host": f"{m('host')}.example"})
        _check(client, m, 405, "DELETE", f"/items/{m('method')}")
        _check(
            client,
            m,
            400,
            "POST",
            f"/items/{m('item')}?mode={m('enumvalue')}&{m('qname')}={m('qvalue')}",
            json=good,
            headers={"X-Mode": m("xmode")},
        )
        _check(
            client,
            m,
            400,
            "POST",
            f"/items/{m('item')}?mode=full",
            json=good,
            headers={
                "Host": f"{m('host')}.example",
                "Accept": f"application/{m('accept')}",
                "Authorization": f"Bearer {m('authorization')}",
            },
        )
        _check(
            client,
            m,
            400,
            "POST",
            "/items/x?mode=full",
            content=b'{"value":"ok"}',
            headers={"X-Mode": "x", "Content-Type": f"application/{m('ctype')}"},
        )
        body_cases: list[object] = [
            {"value": [m("typevalue")]},
            {"value": m("longvalue") * 4},
            {"value": "ok", "kind": m("enummember")},
            {"value": "ok", "code": m("patternmember") + "!"},
            {"value": "ok", m("unknownkey"): m("unknownvalue")},
            {"value": "ok", "nested": {m("nestedkey"): {m("deepkey"): m("deepvalue")}}},
            {m("onlykey"): "x"},
            [m("arraymember")],
        ]
        for body in body_cases:
            _check(client, m, 400, "POST", "/items/x?mode=full", json=body, headers={"X-Mode": "x"})
        raw_cases = [
            b"\xff\xfe" + m("nonutf8").encode("ascii"),
            f'{{"{m("truncated")}": '.encode(),
            f'{{"{m("surrogatekey")}\\udc00": 1}}'.encode(),
            f'{{"value": "{m("surrogatevalue")}\\ud800"}}'.encode(),
            f'{{"{m("overflow")}": 1e400}}'.encode(),
            f'{{"{m("nan")}": NaN}}'.encode(),
            f'{{"{m("deep")}": {"[" * 300}{"]" * 300}}}'.encode(),
            f'{{"{m("verydeep")}": {"[" * 100_000}{"]" * 100_000}}}'.encode(),
        ]
        for content in raw_cases:
            _check(
                client,
                m,
                400,
                "POST",
                "/items/x?mode=full",
                content=content,
                headers={"X-Mode": "x", "Content-Type": "application/json"},
            )
        _check(
            client,
            m,
            200,
            "POST",
            f"/items/{m('item')}?mode=full&view={m('view')}&{m('extra')}=1",
            json={"value": m("value"), "nested": {"inner": m("inner")}},
            headers={
                "X-Mode": m("xmode"),
                "Host": f"{m('host')}.example",
                "Accept": f"application/{m('accept')}",
                "Authorization": f"Bearer {m('authorization')}",
            },
        )
        _check(client, m, 200, "GET", f"/plain/{m('name')}")
    with TestClient(_openapi_app(limits={"request_body_bytes": 64}), follow_redirects=False) as client:
        _check(
            client,
            m,
            413,
            "POST",
            f"/items/{m('item')}?mode=full",
            json={"value": "ok", m("bigkey"): m("bigvalue") * 4},
            headers={"X-Mode": "x"},
        )


def test_server_errors_never_echo_the_request() -> None:
    """A raising handler and a response failing its schema answer the fixed plain 500, whatever they carried.

    Both exceptions quote the request's path parameter (the contract error
    through the full response-schema diagnostic); only the server sees them.
    """
    m = _Markers()
    with TestClient(_openapi_app(), raise_server_exceptions=False, follow_redirects=False) as client:
        _check(client, m, 500, "GET", f"/explode/{m('explode')}", headers={"X-Mode": m("xmode")})
        _check(client, m, 500, "GET", f"/invalid/{m('invalid')}?{m('qname')}={m('qvalue')}")
    with TestClient(_openapi_app()) as client:
        marker = m("raised")
        with pytest.raises(OpenAPIContractError, match=marker):
            client.get(f"/invalid/{marker}")
        with pytest.raises(RuntimeError, match=marker):
            client.get(f"/explode/{marker}")


def test_json_get_app_responses_never_echo_the_request() -> None:
    """The JSON GET application's 404, 405, 406, 304 and 200 carry only server text."""
    m = _Markers()
    app = json_get_app({"name": "fixed"}, path="/doc", profile="https://example.test/profile")
    with TestClient(app, follow_redirects=False) as client:
        etag = client.get("/doc").headers["etag"]
        _check(client, m, 404, "GET", f"/{m('path')}")
        _check(client, m, 404, "GET", f"/doc/{_encoded(m('pathenc'))}")
        _check(client, m, 404, "GET", f"/doc%0A{m('newline')}")
        _check(client, m, 404, "GET", f"/doc%00{m('nul')}")
        _check(client, m, 404, "GET", "/doc/", headers={"Host": f"{m('host')}.example"})
        _check(client, m, 405, "POST", f"/doc?{m('qname')}={m('qvalue')}", content=m("body").encode())
        _check(client, m, 406, "GET", "/doc", headers={"Accept": f"application/{m('accept')}"})
        _check(client, m, 406, "GET", "/doc", headers={"Accept": f"{m('acceptbad')};;q=x"})
        _check(client, m, 304, "GET", "/doc", headers={"If-None-Match": f'{etag}, "{m("etag")}"'})
        _check(
            client,
            m,
            200,
            "GET",
            f"/doc?{m('qname')}={m('qvalue')}",
            headers={
                "Host": f"{m('host')}.example",
                "If-None-Match": f'"{m("etag")}"',
                "Authorization": f"Bearer {m('authorization')}",
                "Content-Type": f"application/{m('ctype')}",
            },
        )


@pytest.fixture
def served_file(tmp_path: Path) -> Path:
    """A small file served by the file-map application."""
    path = tmp_path / "file.txt"
    path.write_bytes(b"fixed file content")
    return path


def test_file_map_app_responses_never_echo_the_request(served_file: Path) -> None:
    """The file map's 404, 405, range errors and 200 carry only server text."""
    m = _Markers()
    with TestClient(create_file_map_app({"/file.txt": served_file}), follow_redirects=False) as client:
        _check(client, m, 404, "GET", f"/{m('path')}")
        _check(client, m, 404, "GET", f"/{_encoded(m('pathenc'))}")
        _check(client, m, 404, "GET", f"/file.txt%0A{m('newline')}")
        _check(client, m, 404, "GET", f"/file.txt%00{m('nul')}")
        _check(client, m, 404, "GET", "/file.txt/", headers={"Host": f"{m('host')}.example"})
        _check(client, m, 405, "POST", f"/file.txt?{m('qname')}={m('qvalue')}", content=m("body").encode())
        _check(client, m, 400, "GET", "/file.txt", headers={"Range": f"bytes={m('range')}"})
        _check(client, m, 400, "GET", "/file.txt", headers={"Range": f"{m('rangeunit')}=0-1"})
        _check(
            client,
            m,
            200,
            "GET",
            f"/file.txt?{m('qname')}={m('qvalue')}",
            headers={
                "Host": f"{m('host')}.example",
                "Accept": f"application/{m('accept')}",
                "If-None-Match": f'"{m("etag")}"',
                "Authorization": f"Bearer {m('authorization')}",
            },
        )


def test_composed_app_responses_never_echo_the_request(served_file: Path) -> None:
    """The composition root's own 404s and its children's answers carry only server text."""
    m = _Markers()
    app = compose_asgi_apps(
        [
            ASGIAppMount("/json", json_get_app({"name": "fixed"})),
            ASGIAppMount("/files", create_file_map_app({"/file.txt": served_file})),
        ]
    )
    with TestClient(app, follow_redirects=False) as client:
        _check(client, m, 404, "GET", f"/{m('path')}")
        _check(client, m, 404, "GET", f"/{_encoded(m('pathenc'))}/x")
        _check(client, m, 404, "GET", f"/json/{m('child')}")
        _check(client, m, 307, "GET", "/json", headers={"Host": f"{m('host')}.example"})
        _check(client, m, 307, "POST", f"/json?{m('qname')}={m('qvalue')}", headers={"Host": f"{m('host')}.example"})
        assert client.get("/json", headers={"Host": "evil.example"}).headers["location"] == "/json/"
        _check(client, m, 404, "GET", f"/json%0A{m('newline')}")
        _check(client, m, 404, "GET", f"/files/file.txt%0A{m('childnewline')}")
        _check(client, m, 404, "GET", f"/files/{m('nul')}%00")
        _check(client, m, 405, "POST", f"/files/file.txt?{m('qname')}={m('qvalue')}", content=m("body").encode())
        _check(client, m, 406, "GET", "/json/", headers={"Accept": f"text/{m('accept')}"})
        _check(
            client,
            m,
            200,
            "GET",
            f"/json/?{m('qname')}={m('qvalue')}",
            headers={"Host": f"{m('host')}.example", "Authorization": f"Bearer {m('authorization')}"},
        )


def _constructors(served_file: Path) -> dict[str, tuple[Starlette, tuple[str, ...]]]:
    """Each shared constructor with the trailing-slash variants of its routes."""
    return {
        "openapi": (_openapi_app(), ("/plain/x/",)),
        "json_get_app": (json_get_app({"name": "fixed"}, path="/doc"), ("/doc/",)),
        "file_map": (create_file_map_app({"/file.txt": served_file}), ("/file.txt/",)),
        "compose": (
            compose_asgi_apps(
                [
                    ASGIAppMount("/json", json_get_app({"name": "fixed"}, path="/doc")),
                    ASGIAppMount("/files", create_file_map_app({"/file.txt": served_file})),
                ]
            ),
            ("/json/doc/", "/files/file.txt/"),
        ),
    }


@pytest.mark.parametrize("name", ["openapi", "json_get_app", "file_map", "compose"])
def test_trailing_slash_variants_are_not_redirected_from_host(name: str, served_file: Path) -> None:
    """No constructor answers a slash variant with a redirect built from ``Host``."""
    app, paths = _constructors(served_file)[name]
    with TestClient(app, follow_redirects=False) as client:
        for path in paths:
            response = client.get(path, headers={"Host": "evil.example"})
            assert response.status_code == 404, (path, response.status_code)
            assert "location" not in response.headers
            assert "evil" not in response.text


@pytest.mark.parametrize("root_path", ["", "/deploy"])
def test_compose_redirects_a_bare_mount_path_to_a_server_built_location(root_path: str, served_file: Path) -> None:
    """A mount path without its slash answers ``307`` to a relative target built from configuration only."""
    app = compose_asgi_apps(
        [
            ASGIAppMount("/json", json_get_app({"name": "fixed"}, path="/doc")),
            ASGIAppMount(
                "/outer", compose_asgi_apps([ASGIAppMount("/files", create_file_map_app({"/f": served_file}))])
            ),
        ]
    )
    with TestClient(app, follow_redirects=False, root_path=root_path) as client:
        for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            for path, target in (("/json", "/json/"), ("/outer", "/outer/"), ("/outer/files", "/outer/files/")):
                response = client.request(method, f"{root_path}{path}?evilquery=1", headers={"Host": "evil.example"})
                assert (response.status_code, response.headers.get("location")) == (307, root_path + target)
                assert "evil" not in response.text
        assert client.get(f"{root_path}/json%0A").status_code == 404


@pytest.mark.parametrize("name", ["openapi", "json_get_app", "file_map", "compose"])
@pytest.mark.parametrize("character", ["\x00", "\n", "\x1f", "\x7f"])
def test_control_characters_in_the_root_path_answer_the_fixed_404(name: str, character: str, served_file: Path) -> None:
    """The guard also covers a control character in ``root_path``, as set by a server."""
    app, _paths = _constructors(served_file)[name]

    async def rooted(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            scope = {**scope, "root_path": f"/a{character}", "path": f"/a{character}{scope['path']}"}
        await app(scope, receive, send)

    with TestClient(rooted, follow_redirects=False) as client:
        response = client.get("/doc")
    assert (response.status_code, response.text) == (404, "Not Found")
    assert response.headers["content-type"].startswith("text/plain")


@pytest.mark.parametrize("name", ["openapi", "json_get_app", "file_map", "compose"])
def test_a_query_string_that_is_not_utf8_answers_the_fixed_400(name: str, served_file: Path) -> None:
    """Raw query bytes a server passes through never reach ``Request.url``'s strict decoding."""
    app, _paths = _constructors(served_file)[name]
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/doc",
        "raw_path": b"/doc",
        "root_path": "",
        "query_string": b"a=\xff&We+have+moved",
        "headers": [(b"host", b"evil.example")],
        "server": ("testserver", 80),
        "client": ("testclient", 50000),
    }
    asyncio.run(app(scope, receive, send))
    assert sent[0]["status"] == 400
    assert b"".join(m.get("body", b"") for m in sent[1:]) == b"Bad Request"


def test_composed_root_answers_control_characters_for_unguarded_children(served_file: Path) -> None:
    """A child without the shared guard never sees a control-character path; a guarded one answers itself."""
    seen: list[str] = []

    async def unguarded(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"reached"})

    plain = Starlette()
    plain.mount("/", unguarded)
    app = compose_asgi_apps(
        [ASGIAppMount("/plain", plain), ASGIAppMount("/files", create_file_map_app({"/file.txt": served_file}))]
    )
    with TestClient(app, follow_redirects=False) as client:
        assert client.get("/plain/x").text == "reached"
        response = client.get("/plain/x%0A")
        assert (response.status_code, response.text) == (404, "Not Found")
        response = client.get("/files/file.txt%0A")
        assert (response.status_code, response.text) == (404, "Not Found")
    assert seen == ["/plain/x"]
