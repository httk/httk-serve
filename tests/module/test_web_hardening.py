"""Untrusted-input hardening of the site application: 404 page, routes, functions, POST bounds, headers, publish."""

import asyncio
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import unquote

import pytest
from starlette.testclient import TestClient

from httk.serve.web.api import create_asgi_app, publish
from httk.serve.web.engine.site_engine import SiteEngine
from httk.serve.web.model.config import SiteConfig
from httk.serve.web.runtime.asgi import DEFAULT_PAGE_HEADERS, DEFAULT_WEB_LIMITS, MAX_FORM_FIELDS, MAX_FORM_FILES
from httk.serve.web.widgets.table import TableRuntime

_PAGE_TEMPLATE = (
    "<main data-route='{{ page.relurl }}' data-base='{{ page.relbaseurl }}' "
    "data-abs='{{ page.absurl }}' data-fn='{{ page.functionurl }}'>{{ greeting }}{{ content }}</main>"
)


def _site(tmp_path: Path, *, not_found_page: bool = True) -> Path:
    src = tmp_path / "src"
    for name in ("content", "static", "templates", "functions"):
        (src / name).mkdir(parents=True)
    (src / "templates" / "default.html.j2").write_text(_PAGE_TEMPLATE, encoding="utf-8")
    (src / "templates" / "base_default.html.j2").write_text("{{ content }}", encoding="utf-8")
    (src / "templates" / "greeting_fragment.html.j2").write_text("Hello {{ result }}!", encoding="utf-8")
    (src / "content" / "index.md").write_text("Front page", encoding="utf-8")
    (src / "content" / "about.md").write_text("About page", encoding="utf-8")
    (src / "content" / "sub").mkdir()
    (src / "content" / "sub" / "page.md").write_text("Sub page", encoding="utf-8")
    (src / "static" / "style.css").write_text("body{}", encoding="utf-8")
    if not_found_page:
        (src / "content" / "404.md").write_text("---\ntitle: Not found\n---\n\nCustom missing page", encoding="utf-8")
    return src


def _client(src: Path, **options: object) -> TestClient:
    return TestClient(create_asgi_app(src, table_token_secret="s" * 32, **options))  # type: ignore[arg-type]


# -- 404 page -------------------------------------------------------------------------------


def test_missing_route_renders_the_site_404_page_without_request_text(tmp_path: Path) -> None:
    with _client(_site(tmp_path)) as client:
        top = client.get("/no-such-page")
        nested = client.get("/a/b/no-such-page")
    assert top.status_code == 404 and nested.status_code == 404
    assert "Custom missing page" in top.text
    assert top.headers["content-type"].startswith("text/html")
    assert "data-route='404'" in top.text and "data-base='.'" in top.text
    assert "data-abs='404'" in top.text and "data-fn='404'" in top.text
    # Only the relative base follows the requested depth, so the page's links resolve.
    assert "data-route='404'" in nested.text and "data-base='../..'" in nested.text
    assert "no-such-page" not in top.text + nested.text


def test_missing_route_without_a_404_page_answers_plain_not_found(tmp_path: Path) -> None:
    with _client(_site(tmp_path, not_found_page=False)) as client:
        response = client.get("/no-such-page")
    assert response.status_code == 404
    assert response.text == "Not Found"
    assert response.headers["content-type"].startswith("text/plain")


def test_not_found_page_depth_is_capped(tmp_path: Path) -> None:
    with SiteEngine(SiteConfig.from_srcdir(_site(tmp_path))) as engine:
        result = engine.render_not_found(depth=10_000)
        assert result is not None and result.status_code == 404
        assert result.body.decode().count("..") == 128


def test_default_combined_site_ships_a_404_page() -> None:
    from httk.serve.combined.api import _default_site

    with SiteEngine(SiteConfig.from_srcdir(_default_site())) as engine:
        result = engine.render_not_found()
    assert result is not None and result.status_code == 404
    assert b"Page not found" in result.body


def test_failing_404_page_falls_back_to_plain_not_found(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    src = _site(tmp_path)
    (src / "content" / "404.md").write_text("---\ntemplate: broken\n---\n\nx", encoding="utf-8")
    (src / "templates" / "broken.html.j2").write_text("{{ undefined_call() }}", encoding="utf-8")
    with caplog.at_level(logging.ERROR, logger="httk.serve.web.runtime.asgi"), _client(src) as client:
        response = client.get("/missing")
    assert (response.status_code, response.text) == (404, "Not Found")
    assert "404 page could not be rendered" in caplog.text


# -- Site function parameters ---------------------------------------------------------------


def _function_site(tmp_path: Path, execute: str, spec: str = "name") -> Path:
    src = _site(tmp_path)
    (src / "functions" / "hello.py").write_text(execute, encoding="utf-8")
    (src / "content" / "greet.md").write_text(
        f"---\ngreeting-function: hello:{spec}:greeting_fragment\n---\n\nBody", encoding="utf-8"
    )
    return src


def test_function_receives_only_declared_parameters(tmp_path: Path) -> None:
    src = _function_site(
        tmp_path,
        "def execute(name, global_data, title='-'):\n    return f'{title} {name.upper()}'\n",
        spec="name,?title,!skip",
    )
    with _client(src) as client:
        extra = client.get("/greet", params={"name": "Rick", "extra": "1", "global_data": "x"})
        optional = client.get("/greet", params={"name": "Rick", "title": "Dr"})
        excluded = client.get("/greet", params={"name": "Rick", "skip": "1"})
    assert extra.status_code == 200 and "Hello - RICK!" in extra.text
    assert optional.status_code == 200 and "Hello Dr RICK!" in optional.text
    assert excluded.status_code == 200 and "Hello" not in excluded.text


def test_function_with_kwargs_still_receives_every_parameter(tmp_path: Path) -> None:
    src = _function_site(tmp_path, "def execute(name, global_data, **kwargs):\n    return ','.join(sorted(kwargs))\n")
    with _client(src) as client:
        response = client.get("/greet", params={"name": "Rick", "extra": "1", "other": "2"})
    assert response.status_code == 200
    assert "Hello extra,other!" in response.text


def test_function_failure_answers_fixed_500(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    src = _function_site(tmp_path, "def execute(name, global_data):\n    raise RuntimeError('/secret/path')\n")
    with caplog.at_level(logging.ERROR, logger="httk.serve.web.runtime.asgi"), _client(src) as client:
        response = client.get("/greet", params={"name": "Rick"})
    assert (response.status_code, response.text) == (500, "Internal Server Error")
    assert "/secret/path" in caplog.text


# -- Canonical routes -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "//about",
        "/about//",
        "/sub//page",
        "/./about",
        "/sub/./page",
        "/sub/../about",
        "/sub%2F..%2Fabout",
        "/sub%2F%2Fpage",
        "/%2E%2E/about",
        "/sub%5Cpage",
        "/about%5C",
        "/about%0A",
        "/about%00",
        "/about%7F",
        "/about%09",
        "/%20",
        "/%20about",
        "/about%20",
        "/%20.%20",
        "/%2Fstyle.css",
        "/static%2F..%2Fstyle.css",
        "/style.css/",
        "/about.anything",
        "/about.rst",
        "/about.html/",
        "/about.md/",
    ],
)
def test_non_canonical_routes_answer_404(tmp_path: Path, path: str) -> None:
    # Sent as a raw ASGI path: an HTTP client would normalize dot segments and slashes away.
    app = create_asgi_app(_site(tmp_path, not_found_page=False))
    decoded = unquote(path)
    status, body, _ = _asgi_call(app, [], [], method="GET", path=decoded, raw_path=path.encode())
    assert (status, body) == (404, b"Not Found")


@pytest.mark.parametrize(
    ("path", "route", "base"),
    [
        ("/", "index", "."),
        ("/about", "about", "."),
        ("/about/", "about/", ".."),
        ("/about.html", "about.html", "."),
        ("/about.md", "about.md", "."),
        ("/sub/page", "sub/page", ".."),
        ("/sub/page/", "sub/page/", "../.."),
        ("/sub/page.html", "sub/page.html", ".."),
    ],
)
def test_canonical_routes_render_as_before(tmp_path: Path, path: str, route: str, base: str) -> None:
    with _client(_site(tmp_path)) as client:
        response = client.get(path)
    assert response.status_code == 200
    assert f"data-route='{route}'" in response.text
    assert f"data-base='{base}'" in response.text


def test_static_files_and_the_catch_all_route_still_work(tmp_path: Path) -> None:
    with _client(_site(tmp_path)) as client:
        static = client.get("/style.css")
        reserved = client.get("/_httk/serve/nothing")
        asset = client.get("/_httk/serve/assets/nothing.js")
    assert (static.status_code, static.text) == (200, "body{}")
    assert reserved.status_code == 404 and asset.status_code == 404


def test_route_alias_suffix_is_rejected_while_dotted_stems_resolve(tmp_path: Path) -> None:
    src = _site(tmp_path)
    (src / "content" / "release-2.1.md").write_text("Release 2.1", encoding="utf-8")
    with _client(src) as client:
        assert client.get("/about.anything").status_code == 404
        assert client.get("/about.rst").status_code == 404
        dotted = client.get("/release-2.1")
    assert dotted.status_code == 200
    assert "data-route='release-2.1'" in dotted.text
    assert "Release 2.1" in dotted.text


def test_static_files_stream_via_file_response(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _site(tmp_path)
    (src / "static" / "style.css").write_text("0123456789", encoding="utf-8")

    def fail_render(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("static file should stream without SiteEngine.render")

    monkeypatch.setattr(SiteEngine, "render", fail_render)
    with _client(src) as client:
        full = client.get("/style.css")
        partial = client.get("/style.css", headers={"Range": "bytes=0-3"})
    assert (full.status_code, full.text) == (200, "0123456789")
    assert full.headers["x-content-type-options"] == "nosniff"
    assert full.headers["x-frame-options"] == "SAMEORIGIN"
    assert (partial.status_code, partial.text) == (206, "0123")


def test_postvars_requires_exact_media_type(tmp_path: Path) -> None:
    src = _function_site(tmp_path, "def execute(global_data, name='none'):\n    return name\n", "?name")
    with _client(src) as client:
        spoofed = client.post(
            "/greet",
            content=b'{"name":"Alice"}',
            headers={"content-type": "text/plain; x=application/json"},
        )
        exact = client.post(
            "/greet",
            content=b'{"name":"Alice"}',
            headers={"content-type": "application/json; charset=utf-8"},
        )
    assert spoofed.status_code == 200 and "Hello none!" in spoofed.text
    assert exact.status_code == 200 and "Hello Alice!" in exact.text


@pytest.mark.parametrize(
    "body",
    [
        '{"a":' * 10 + "1" + "}" * 10,
        '{"token": 1e400}',
        '{"token": NaN}',
        '{"token": "\\ud800"}',
        '{"token": "a", "token": "b"}',
    ],
)
def test_table_page_enforces_strict_json_limits(tmp_path: Path, body: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each body is refused by the parser itself, before the continuation runs; a valid one reaches it."""
    calls: list[object] = []

    def continuation(_self: object, payload: object) -> dict[str, object]:
        calls.append(payload)
        return {"rows": []}

    monkeypatch.setattr(TableRuntime, "continuation", continuation)
    with _client(_site(tmp_path), limits={"json_depth": 5}) as client:
        response = client.post(
            "/_httk/serve/table/page",
            content=body,
            headers={"content-type": "application/json"},
        )
        control = client.post(
            "/_httk/serve/table/page",
            content=b'{"token": "a"}',
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 400
    assert response.text == "Invalid table pagination request."
    assert control.status_code == 200
    assert calls == [{"token": "a"}]


def test_conflicting_content_type_fields_are_refused(tmp_path: Path) -> None:
    """A body is never parsed by whichever of two ``Content-Type`` fields comes first."""
    src = _function_site(tmp_path, "def execute(global_data, name='none'):\n    return name\n", "?name")
    app = create_asgi_app(src, table_token_secret="s" * 32)
    for first, second in ((b"application/json", b"text/plain"), (b"text/plain", b"application/json")):
        headers = [(b"Content-Type", first), (b"content-type", second)]
        page_status, _body, _calls = _asgi_call(app, [b'{"name":"Alice"}'], headers, path="/greet", raw_path=b"/greet")
        table_status, _body, _calls = _asgi_call(
            app, [b'{"token":"a"}'], headers, path="/_httk/serve/table/page", raw_path=b"/_httk/serve/table/page"
        )
        assert page_status == 400
        assert table_status == 415


def test_dotted_html_stem_resolves_like_the_published_route(tmp_path: Path) -> None:
    src = _site(tmp_path)
    (src / "content" / "release.html.md").write_text("Release notes", encoding="utf-8")
    with _client(src) as client:
        page = client.get("/release.html")
    assert page.status_code == 200
    assert "Release notes" in page.text


def test_unreadable_static_file_answers_the_fixed_500_not_a_truncated_200(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _site(tmp_path)
    locked = src / "static" / "locked.txt"
    locked.write_text("locked", encoding="utf-8")
    real_open = Path.open

    def refuse_locked(self: Path, *args: object, **kwargs: object) -> object:
        if self.name == "locked.txt":
            raise PermissionError("unreadable")
        return real_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "open", refuse_locked)
    with _client(src) as client:
        response = client.get("/locked.txt")
    assert response.status_code == 500
    assert "locked" not in response.text


# -- POST bounds ----------------------------------------------------------------------------


def _asgi_post(app: object, body_chunks: list[bytes], headers: list[tuple[bytes, bytes]]) -> tuple[int, bytes, int]:
    """Drive one POST to ``/`` through the ASGI app directly."""

    return _asgi_call(app, body_chunks, headers)


def _asgi_call(
    app: object,
    body_chunks: list[bytes],
    headers: list[tuple[bytes, bytes]],
    *,
    method: str = "POST",
    path: str = "/",
    raw_path: bytes = b"/",
    query_string: bytes = b"",
) -> tuple[int, bytes, int]:
    """Drive one request through the ASGI app directly, returning status, body and receive calls."""

    received = 0
    messages: list[dict[str, object]] = []
    chunks: Iterator[bytes] = iter(body_chunks)

    async def receive() -> dict[str, object]:
        nonlocal received
        received += 1
        chunk = next(chunks, None)
        if chunk is None:
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.request", "body": chunk, "more_body": True}

    async def send(message: dict[str, object]) -> None:
        messages.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": raw_path,
        "root_path": "",
        "query_string": query_string,
        "headers": headers,
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
        "state": {},
    }
    asyncio.run(app(scope, receive, send))  # type: ignore[operator]
    status = next(message["status"] for message in messages if message["type"] == "http.response.start")
    body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")  # type: ignore[misc]
    return status, body, received  # type: ignore[return-value]


def test_chunked_body_over_the_limit_answers_413_before_buffering_it(tmp_path: Path) -> None:
    app = create_asgi_app(_site(tmp_path), limits={"request_body_bytes": 1000})
    form = [(b"content-type", b"application/x-www-form-urlencoded")]
    status, body, received = _asgi_post(app, [b"a=" + b"x" * 600] * 20, form)
    assert (status, body) == (413, b"Content Too Large")
    assert received == 2
    status, body, _ = _asgi_post(app, [b"a=1", b"&b=2"], form)
    assert status == 200


@pytest.mark.parametrize("value", [b"12abc", b"+5", b"-1", b"1_0", b"0x5", b"5, 5", b"\xd9\xa5"])
def test_non_digit_content_length_answers_400(tmp_path: Path, value: bytes) -> None:
    app = create_asgi_app(_site(tmp_path))
    status, body, received = _asgi_post(app, [b"hello"], [(b"content-length", value)])
    assert (status, body, received) == (400, b"Bad Request", 0)


def test_declared_content_length_over_the_limit_answers_413_unread(tmp_path: Path) -> None:
    app = create_asgi_app(_site(tmp_path), limits={"request_body_bytes": 10})
    status, body, received = _asgi_post(app, [b"x" * 11], [(b"content-length", b"11")])
    assert (status, body, received) == (413, b"Content Too Large", 0)


def test_every_post_content_type_is_bounded(tmp_path: Path) -> None:
    with _client(_site(tmp_path), limits={"request_body_bytes": 100}) as client:
        for content_type in ("text/plain", "application/octet-stream", "application/json"):
            response = client.post("/", content=b"x" * 101, headers={"content-type": content_type})
            assert (response.status_code, response.text) == (413, "Content Too Large")


def test_multipart_caps_answer_400_and_uploads_map_to_file_names(tmp_path: Path) -> None:
    src = _function_site(
        tmp_path, "def execute(name, upload, global_data):\n    return f'{name}:{upload}'\n", "name,upload"
    )
    with _client(src) as client:
        ok = client.post("/greet", data={"name": "Rick"}, files={"upload": ("a.txt", b"abc", "text/plain")})
        files = client.post(
            "/greet", files=[("upload", (f"{index}.txt", b"x", "text/plain")) for index in range(MAX_FORM_FILES + 1)]
        )
        fields = client.post(
            "/greet", files={"upload": ("a.txt", b"x")}, data={f"f{i}": "1" for i in range(MAX_FORM_FIELDS + 1)}
        )
        no_boundary = client.post("/greet", content=b"--x\r\n", headers={"content-type": "multipart/form-data"})
    assert ok.status_code == 200 and "Hello Rick:a.txt!" in ok.text
    assert (files.status_code, files.text) == (400, "Bad Request")
    assert (fields.status_code, fields.text) == (400, "Bad Request")
    assert (no_boundary.status_code, no_boundary.text) == (400, "Bad Request")


def test_multipart_with_a_mixed_case_content_type_name_keeps_its_fields(tmp_path: Path) -> None:
    src = _function_site(tmp_path, "def execute(name, global_data):\n    return name.upper()\n")
    body = b'--b\r\nContent-Disposition: form-data; name="name"\r\n\r\nrick\r\n--b--\r\n'
    for header_name in (b"content-type", b"Content-Type"):
        status, page, _received = _asgi_call(
            create_asgi_app(src),
            [body],
            [(header_name, b"multipart/form-data; boundary=b"), (b"host", b"testserver")],
            path="/greet",
            raw_path=b"/greet",
        )
        assert status == 200
        assert b"Hello RICK!" in page


def test_urlencoded_field_cap_answers_400(tmp_path: Path) -> None:
    with _client(_site(tmp_path)) as client:
        response = client.post(
            "/",
            content="&".join(f"f{index}=1" for index in range(MAX_FORM_FIELDS + 1)),
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
    assert (response.status_code, response.text) == (400, "Bad Request")


@pytest.mark.parametrize(
    "body",
    [
        "[" * 300 + "]" * 300,
        '{"a":' * 300 + "1" + "}" * 300,
        "[" * 200_000 + "]" * 200_000,
        '{"a": NaN}',
        '{"a": 1e400}',
        '{"a": "\\ud800"}',
    ],
)
def test_strict_json_violations_answer_400(tmp_path: Path, body: str) -> None:
    with _client(_site(tmp_path)) as client:
        response = client.post("/", content=body, headers={"content-type": "application/json"})
    assert (response.status_code, response.text) == (400, "Bad Request")


def test_json_depth_limit_is_configurable(tmp_path: Path) -> None:
    body = json.dumps({"a": [[1]]})
    with _client(_site(tmp_path), limits={"json_depth": 2}) as client:
        response = client.post("/", content=body, headers={"content-type": "application/json"})
    assert response.status_code == 400


def test_limits_are_validated_at_construction(tmp_path: Path) -> None:
    src = _site(tmp_path)
    assert DEFAULT_WEB_LIMITS == {"request_body_bytes": 1_000_000, "json_depth": 256}
    with pytest.raises(ValueError):
        create_asgi_app(src, limits={"table_body_bytes": 1})  # type: ignore[typeddict-unknown-key]
    with pytest.raises(TypeError):
        create_asgi_app(src, limits={"request_body_bytes": True})
    with pytest.raises(ValueError):
        create_asgi_app(src, limits={"json_depth": 0})


# -- Headers --------------------------------------------------------------------------------


def _header_site(tmp_path: Path) -> Path:
    src = _site(tmp_path)
    (src / "templates" / "headers.html.j2").write_text(
        "{% if request.headers.get('accept-language') %}localized{% endif %}{{ content }}", encoding="utf-8"
    )
    (src / "templates" / "query.html.j2").write_text(
        "{% if query.q %}searched{% endif %}{{ content }}", encoding="utf-8"
    )
    (src / "content" / "headers.md").write_text("---\ntemplate: headers\n---\n\nHeaders", encoding="utf-8")
    (src / "content" / "query.md").write_text("---\ntemplate: query\n---\n\nQuery", encoding="utf-8")
    (src / "content" / "fnheaders.md").write_text(
        "---\ngreeting-function: reads:?q:greeting_fragment\n---\n\nFunction", encoding="utf-8"
    )
    (src / "functions" / "reads.py").write_text(
        "def execute(global_data, q=None):\n    return 'agent' if global_data['request'].headers.get('user-agent') else ''\n",
        encoding="utf-8",
    )
    (src / "content" / "table.md").write_text('{{ widget("table", provider="rows", page_size=1) }}', encoding="utf-8")
    (src / "content" / "onepage.md").write_text('{{ widget("table", provider="rows", page_size=5) }}', encoding="utf-8")
    (src / "functions" / "rows.py").write_text(
        """from httk.serve.web import TablePage

def provide(context, request, **provider_args):
    start = int(request.cursor or "0")
    rows = [{"value": n} for n in range(start, min(start + request.page_size, 3))]
    more = start + request.page_size < 3
    return TablePage.from_rows(rows, columns=["value"], next_cursor=str(start + request.page_size) if more else None)
""",
        encoding="utf-8",
    )
    return src


def test_default_page_headers_on_pages_static_files_and_errors(tmp_path: Path) -> None:
    with _client(_header_site(tmp_path)) as client:
        responses = [
            client.get("/"),
            client.get("/style.css"),
            client.get("/missing"),
            client.post("/", content=b"x" * 2_000_000),
        ]
    assert [response.status_code for response in responses] == [200, 200, 404, 413]
    for response in responses:
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "SAMEORIGIN"
        assert "content-security-policy" not in response.headers
    assert dict(DEFAULT_PAGE_HEADERS) == {"X-Content-Type-Options": "nosniff", "X-Frame-Options": "SAMEORIGIN"}
    # Static files keep their (absent) caching.
    assert "cache-control" not in responses[1].headers


def test_headers_option_overrides_adds_and_removes(tmp_path: Path) -> None:
    headers = {
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'self'",
        "Cache-Control": "max-age=60",
    }
    with _client(_header_site(tmp_path), headers=headers) as client:
        page = client.get("/")
        posted = client.post("/", data={"a": "1"})
    assert page.headers["x-frame-options"] == "DENY"
    assert page.headers["content-security-policy"] == "default-src 'self'"
    assert page.headers["cache-control"] == "max-age=60"
    # A page that needs no-store overrides the operator's caching.
    assert posted.headers["cache-control"] == "no-store"
    with _client(_header_site(tmp_path / "removed"), headers={"X-Frame-Options": None}) as client:
        removed = client.get("/")
    assert "x-frame-options" not in removed.headers
    assert removed.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize(
    ("headers", "error"),
    [
        ({"X-Bad": "a\r\nb"}, ValueError),
        ({"Bad Name": "x"}, ValueError),
        ({"Content-Type": "text/plain"}, ValueError),
        ({"content-length": "1"}, ValueError),
        ({"X-Empty": ""}, ValueError),
        ({"X-Number": 1}, TypeError),
    ],
)
def test_invalid_header_settings_are_refused(
    tmp_path: Path, headers: dict[str, object], error: type[Exception]
) -> None:
    with pytest.raises(error):
        create_asgi_app(_site(tmp_path), headers=headers)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("method", "path", "options", "no_store"),
    [
        ("GET", "/", {}, False),
        ("GET", "/query?q=x", {}, False),
        ("GET", "/onepage", {}, False),
        ("GET", "/table", {}, True),
        ("POST", "/", {"data": {"a": "1"}}, True),
        ("POST", "/", {}, True),
        ("GET", "/headers", {"headers": {"accept-language": "sv"}}, True),
        ("GET", "/fnheaders", {}, True),
        ("GET", "/missing", {}, False),
    ],
)
def test_no_store_exactly_for_tokens_and_unkeyed_request_data(
    tmp_path: Path, method: str, path: str, options: dict[str, object], no_store: bool
) -> None:
    with _client(_header_site(tmp_path)) as client:
        response = client.request(method, path, **options)  # type: ignore[arg-type]
    assert response.status_code in {200, 404}
    assert (response.headers.get("cache-control") == "no-store") is no_store


def test_table_and_asset_endpoints_keep_their_caching(tmp_path: Path) -> None:
    with _client(_header_site(tmp_path)) as client:
        page = client.get("/table")
        css = client.get("/_httk/serve/assets/serve-table.css")
        continuation = client.post("/_httk/serve/table/page", json={"token": "x", "route": "table", "widget_id": "w"})
    assert page.status_code == 200
    assert css.headers["cache-control"] == "public, max-age=3600"
    assert continuation.headers["cache-control"] == "no-store"


# -- Guard ----------------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/%0A", "/about%0A", "/sub/page%0D", "/%1B", "/%7F", "/_httk/serve/table/page%0A"])
def test_control_characters_answer_404(tmp_path: Path, path: str) -> None:
    with _client(_site(tmp_path)) as client:
        response = client.get(path)
    assert (response.status_code, response.text) == (404, "Not Found")


def test_trailing_slash_redirects_are_off(tmp_path: Path) -> None:
    with _client(_site(tmp_path)) as client:
        response = client.get("/_httk/serve/table/page/", follow_redirects=False)
    assert response.status_code == 404
    assert "location" not in response.headers


# -- Publish --------------------------------------------------------------------------------


def test_publish_skips_static_symlinks_escaping_the_static_dir(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    src = _site(tmp_path)
    secret = tmp_path / "secret.txt"
    secret.write_text("outside", encoding="utf-8")
    (src / "static" / "escape.txt").symlink_to(secret)
    (src / "static" / "inside.txt").symlink_to(src / "static" / "style.css")
    with caplog.at_level(logging.WARNING, logger="httk.serve.web.publishing.static"):
        report = publish(src, tmp_path / "public", "https://example.test")
    assert not (tmp_path / "public" / "escape.txt").exists()
    assert (tmp_path / "public" / "inside.txt").read_text(encoding="utf-8") == "body{}"
    assert (tmp_path / "public" / "style.css").exists()
    assert any("escape.txt" in warning for warning in report.warnings)
    assert "escape.txt" in caplog.text


# -- Review fixes: raw query strings, page headers on fixed answers, provider failures ----


def _router_call(
    app: object, *, method: str = "GET", path: str = "/", query_string: bytes = b""
) -> tuple[int, dict[str, str], bytes]:
    """Drive one request through the site application's router, past the shared guard.

    This shows the web application itself is safe without the guard in front of it.
    """

    messages: list[dict[str, object]] = []

    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, object]) -> None:
        messages.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "root_path": "",
        "query_string": query_string,
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
        "state": {},
        "app": app,
    }
    asyncio.run(app.router(scope, receive, send))  # type: ignore[attr-defined]
    start = next(message for message in messages if message["type"] == "http.response.start")
    headers = {name.decode("latin-1"): value.decode("latin-1") for name, value in start["headers"]}  # type: ignore[attr-defined]
    body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")  # type: ignore[misc]
    return start["status"], headers, body  # type: ignore[return-value]


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("GET", "/", 200),
        ("GET", "/missing", 404),
        ("GET", "/_httk/serve/x", 404),
        ("POST", "/_httk/serve/assets/x", 405),
        ("GET", "/_httk/serve/assets/missing.css", 404),
    ],
)
def test_non_utf8_query_strings_never_fail_the_application(tmp_path: Path, method: str, path: str, status: int) -> None:
    app = create_asgi_app(_site(tmp_path))
    answered, headers, _body = _router_call(app, method=method, path=path, query_string=b"a=\xff&b=%FF")
    assert answered == status
    assert headers["x-content-type-options"] == "nosniff"
    # Behind the shared guard the same request answers a fixed 400 before the application.
    guarded, guarded_body, _calls = _asgi_call(
        app, [], [], method=method, path=path, raw_path=path.encode("ascii"), query_string=b"a=\xff"
    )
    assert (guarded, guarded_body) == (400, b"Bad Request")


@pytest.mark.parametrize(
    ("method", "path", "status", "allow"),
    [
        ("GET", "/_httk/serve/unknown", 404, None),
        ("POST", "/_httk/serve/unknown", 404, None),
        ("PUT", "/_httk/serve/unknown", 404, None),
        ("POST", "/_httk/serve/assets/serve-table.css", 405, "GET, HEAD"),
        ("DELETE", "/_httk/serve/assets/serve-table.css", 405, "GET, HEAD"),
        ("GET", "/_httk/serve/assets/missing.css", 404, None),
        ("PUT", "/", 405, "GET, HEAD, POST"),
        ("OPTIONS", "/", 405, "GET, HEAD, POST"),
        ("DELETE", "/missing", 405, "GET, HEAD, POST"),
        ("PATCH", "/about", 405, "GET, HEAD, POST"),
    ],
)
def test_fixed_text_answers_carry_the_page_headers(
    tmp_path: Path, method: str, path: str, status: int, allow: str | None
) -> None:
    with _client(_site(tmp_path), headers={"X-Frame-Options": "DENY", "X-Operator": "set"}) as client:
        response = client.request(method, path)
    assert response.status_code == status
    assert response.text == {404: "Not Found", 405: "Method Not Allowed"}[status]
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["x-operator"] == "set"
    assert response.headers.get("allow") == allow
    if method != "GET":
        assert response.headers["cache-control"] == "no-store"


def test_head_is_still_answered_by_pages_and_assets(tmp_path: Path) -> None:
    with _client(_header_site(tmp_path)) as client:
        client.get("/table")  # registers the table widget's assets
        page = client.head("/")
        asset = client.head("/_httk/serve/assets/serve-table.css")
    assert (page.status_code, asset.status_code) == (200, 200)


def test_table_page_endpoint_still_answers_its_own_405(tmp_path: Path) -> None:
    with _client(_site(tmp_path)) as client:
        responses = [client.request(method, "/_httk/serve/table/page") for method in ("GET", "PUT")]
    for response in responses:
        assert (response.status_code, response.headers["allow"]) == (405, "POST")


def test_table_provider_failure_on_get_answers_a_cacheable_fixed_500(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    src = _site(tmp_path)
    (src / "content" / "broken.md").write_text('{{ widget("table", provider="broken") }}', encoding="utf-8")
    (src / "functions" / "broken.py").write_text(
        "def provide(context, request, **provider_args):\n    raise RuntimeError('provider secret detail')\n",
        encoding="utf-8",
    )
    with caplog.at_level(logging.ERROR), _client(src) as client:
        response = client.get("/broken?q=PLEASE-LOG-IN-AT-EVIL")
    assert (response.status_code, response.text) == (500, "Table provider could not load this page.")
    assert response.headers["x-content-type-options"] == "nosniff"
    # A fixed text that depends on neither a token nor unkeyed request data needs no no-store.
    assert "cache-control" not in response.headers
    assert "EVIL" not in response.text
    assert "provider secret detail" not in response.text
