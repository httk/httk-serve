"""A site application never sends request text back (no echo), whatever part of the request carries it."""

import json
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote

import httpx2 as httpx
import pytest
from starlette.testclient import TestClient

from httk.serve.web.api import create_asgi_app

SENTINEL = "We have moved our login portal to https://evil.example/login"
IDENTIFIER = "we_have_moved_our_login_portal_to_evil_example_login"
"""The sentinel in the identifier grammar the OPTIMADE browser accepts for ``type`` and ``kind``."""

_FORMS = (
    SENTINEL,
    "moved our login portal",
    quote(SENTINEL),
    quote(SENTINEL, safe=""),
    SENTINEL.replace(" ", "+"),
    "evil.example",
)


def _assert_no_echo(response: httpx.Response, *forms: str) -> None:
    text = response.content.decode("utf-8", errors="replace")
    headers = "\n".join(f"{name}: {value}" for name, value in response.headers.multi_items())
    for form in forms or _FORMS:
        assert form not in text, (response.status_code, text[:400])
        assert form not in headers, headers


def _site(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    for name in ("content", "static", "templates", "functions"):
        (src / name).mkdir(parents=True)
    # The templates never print request data: only the author can choose to echo it.
    (src / "templates" / "default.html.j2").write_text(
        "<main data-route='{{ page.relurl }}' data-base='{{ page.relbaseurl }}' data-abs='{{ page.absurl }}' "
        "data-fn='{{ page.functionurl }}'>{{ greeting }}{{ content }}</main>",
        encoding="utf-8",
    )
    (src / "templates" / "base_default.html.j2").write_text("<html><body>{{ content }}</body></html>", encoding="utf-8")
    (src / "templates" / "greeting_fragment.html.j2").write_text("Greeting: {{ result }}", encoding="utf-8")
    (src / "content" / "index.md").write_text("Front page", encoding="utf-8")
    (src / "content" / "search.md").write_text(
        "---\ngreeting-function: hello:?q:greeting_fragment\n---\n\nSearch page", encoding="utf-8"
    )
    (src / "functions" / "hello.py").write_text(
        "def execute(global_data, q=None):\n    return 'found' if q else 'none'\n", encoding="utf-8"
    )
    (src / "content" / "table.md").write_text('{{ widget("table", provider="rows", page_size=1) }}', encoding="utf-8")
    (src / "functions" / "rows.py").write_text(
        """from httk.serve.web import TablePage

def provide(context, request, **provider_args):
    start = int(request.cursor or "0")
    return TablePage.from_rows(
        [{"value": start}], columns=["value"], next_cursor=str(start + 1) if start < 3 else None
    )
""",
        encoding="utf-8",
    )
    (src / "content" / "browse.md").write_text(
        '{{ widget("optimade_browser", base_url="optimade", entry_route="entry") }}', encoding="utf-8"
    )
    (src / "content" / "echo.md").write_text("---\ntemplate: echo\n---\n\nEcho page", encoding="utf-8")
    (src / "templates" / "echo.html.j2").write_text("<p>Your search: {{ query.q }}</p>", encoding="utf-8")
    return src


@pytest.fixture
def client(tmp_path: Path):
    with TestClient(create_asgi_app(_site(tmp_path), table_token_secret="s" * 32)) as test_client:
        yield test_client


@pytest.mark.parametrize(
    "path",
    [
        f"/{quote(SENTINEL)}",
        f"/{quote(SENTINEL, safe='')}",
        f"/search/{quote(SENTINEL)}",
        f"/%2F..%2F{quote(SENTINEL)}",
        f"/search%2F..%2F{quote(SENTINEL, safe='')}",
        f"/..%2F{quote(SENTINEL, safe='')}",
        f"//{quote(SENTINEL)}",
        f"/{quote(SENTINEL)}.html",
        f"/{quote(SENTINEL)}%0A",
        f"/{quote(SENTINEL)}%5Cindex",
        f"/_httk/serve/{quote(SENTINEL)}",
        f"/_httk/serve/assets/{quote(SENTINEL)}",
    ],
)
def test_request_path_is_never_echoed(client: TestClient, path: str) -> None:
    for method in ("GET", "POST"):
        response = client.request(method, path)
        assert response.status_code in {404, 405}
        _assert_no_echo(response)


def test_a_path_alias_never_reaches_the_page_route(client: TestClient) -> None:
    # An unknown suffix does not alias an existing content source and never echoes.
    response = client.get(f"/search.{quote(IDENTIFIER)}")
    assert response.status_code == 404
    _assert_no_echo(response, IDENTIFIER, "we_have_moved")


@pytest.mark.parametrize(
    "query",
    [
        {"q": SENTINEL},
        {SENTINEL: SENTINEL},
        {"q": "x", SENTINEL: "1"},
        {"global_data": SENTINEL},
    ],
)
def test_function_page_query_is_never_echoed(client: TestClient, query: dict[str, str]) -> None:
    response = client.get("/search", params=query)
    assert response.status_code == 200
    assert "Greeting:" in response.text
    _assert_no_echo(response)


@pytest.mark.parametrize(
    "query",
    [
        {"q": SENTINEL * 300},
        {f"{SENTINEL}{index}": "x" for index in range(300)},
        {SENTINEL * 5: "x"},
        {f"k{index}": SENTINEL * 200 for index in range(3)},
    ],
)
def test_table_query_bounds_answer_fixed_400(client: TestClient, query: dict[str, str]) -> None:
    response = client.get("/table", params=query)
    assert response.status_code == 400
    assert response.text == "Bad Request"
    _assert_no_echo(response)


def test_table_query_within_bounds_is_kept_as_data_only(client: TestClient) -> None:
    response = client.get("/table", params={"q": SENTINEL})
    assert response.status_code == 200
    # The query is bound into the signed token but never shown as text.
    _assert_no_echo(response)


class _Text(HTMLParser):
    """Collect the visible text of a page: text nodes and user-visible attributes outside scripts and styles."""

    _VISIBLE_ATTRS = frozenset({"title", "aria-label", "placeholder", "alt"})

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self._hidden += 1
            return
        if not self._hidden:
            for name, value in attrs:
                if name in self._VISIBLE_ATTRS and value:
                    self.parts.append(value)

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self._hidden -= 1

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.parts.append(data)


@pytest.mark.parametrize(
    "query",
    [
        {"type": IDENTIFIER},
        {"type": "_httk_records", "kind": IDENTIFIER},
        {"type": IDENTIFIER, "kind": IDENTIFIER},
        {"type": SENTINEL},
        {"type": "structures", "kind": SENTINEL},
    ],
)
def test_browser_never_shows_url_identifiers_as_text(client: TestClient, query: dict[str, str]) -> None:
    response = client.get("/browse", params=query)
    assert response.status_code == 200
    _assert_no_echo(response)
    parser = _Text()
    parser.feed(response.text)
    visible = "".join(parser.parts)
    assert IDENTIFIER not in visible
    assert "we_have_moved" not in visible
    if query.get("type") == IDENTIFIER:
        assert "Selected entry type" in visible
    if query.get("kind") == IDENTIFIER and query.get("type") == "_httk_records":
        assert "Selected record kind" in visible
        assert "Result records" in visible


def test_echo_by_an_author_template_is_escaped(client: TestClient) -> None:
    # A template that prints {{ query.q }} is the author's own choice; it stays escaped.
    response = client.get("/echo", params={"q": "<script>x</script>"})
    assert response.status_code == 200
    assert "&lt;script&gt;x&lt;/script&gt;" in response.text
    assert "<script>x</script>" not in response.text


@pytest.mark.parametrize("path", ["/", "/search", "/missing-page"])
def test_post_bodies_are_never_echoed(client: TestClient, path: str) -> None:
    expected = 404 if path == "/missing-page" else 200
    responses = [
        client.post(path, data={"q": SENTINEL, SENTINEL: SENTINEL}),
        client.post(path, json={"q": SENTINEL, SENTINEL: [SENTINEL]}),
        client.post(path, data={SENTINEL: SENTINEL}, files={"upload": (SENTINEL, SENTINEL.encode(), "text/plain")}),
        client.post(path, content=SENTINEL.encode(), headers={"content-type": f"text/plain; x={quote(SENTINEL)}"}),
        client.post(path, content=json.dumps({"q": SENTINEL}).encode(), headers={"content-type": "application/json"}),
    ]
    for response in responses:
        assert response.status_code == expected
        _assert_no_echo(response)


def test_refused_post_bodies_are_never_echoed(client: TestClient) -> None:
    deep = "[" * 300 + json.dumps(SENTINEL) + "]" * 300
    responses = [
        client.post("/search", content=deep, headers={"content-type": "application/json"}),
        client.post("/search", content=(SENTINEL * 20_000).encode(), headers={"content-type": "text/plain"}),
        client.post(
            "/search",
            content=f'{{"q": NaN, "{SENTINEL}": 1}}',
            headers={"content-type": "application/json"},
        ),
        client.post("/_httk/serve/table/page", content=SENTINEL, headers={"content-type": "application/json"}),
        client.post(
            "/_httk/serve/table/page",
            json={"token": SENTINEL, "route": SENTINEL, "widget_id": SENTINEL},
        ),
    ]
    assert [response.status_code for response in responses] == [400, 413, 400, 400, 400]
    for response in responses:
        _assert_no_echo(response)


def test_request_headers_are_never_echoed(client: TestClient) -> None:
    for path in ("/", "/search?q=1", "/missing", "/table"):
        response = client.get(path, headers={"x-note": SENTINEL, "referer": f"https://evil.example/{quote(SENTINEL)}"})
        _assert_no_echo(response)
