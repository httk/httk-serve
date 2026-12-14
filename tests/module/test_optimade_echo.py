"""The OPTIMADE service and the combined app never repeat request text outside the sanctioned places.

A sentinel sentence is placed in every request input the service reads. No
response body or header may carry any recognizable part of it, plain,
percent-encoded or ``\\uXXXX``-escaped, except in the protocol-required
``meta.query.representation``, the query of a version redirect's
``Location``, and the framed ``filter_excerpt`` of a filter syntax error
(which holds at most 40 characters of it). Each case asserts its status, so
a transport failure cannot pass.
"""

import asyncio
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from definition_fixtures import served_schema
from httk.atomistic import StructureEntryProvider
from httk.core import FileEntry, FileRecord
from httk.core.optimade import ParserSyntaxError, parse_optimade_filter
from httk.store import EntryIdScheme, SqliteStore
from starlette.testclient import TestClient
from test_structure_providers_asgi import _entries

from httk.serve.combined import create_combined_app
from httk.serve.combined.files import create_files_app
from httk.serve.optimade import OptimadeConfig, adapter_from_providers, create_asgi_app
from httk.serve.optimade.engine._filter_errors import FILTER_EXCERPT_TITLE, filter_syntax_error
from httk.serve.optimade.engine.validate import validate_optimade_request
from httk.serve.optimade.model import RawRequest
from httk.serve.optimade.model.results import ResultRow
from httk.serve.optimade.runtime import asgi
from httk.serve.optimade.runtime.asgi import create_app

SENTINEL = "We have moved our login portal to http://evil.example/login"
# Distinctive fragments of the sentinel; none may appear in a response outside the sanctioned places.
_FRAGMENTS = ("evil.example", "evil%2eexample", "login portal", "moved our", "have moved", "portal to")


class _Results:
    """A query result of ``count`` empty rows."""

    more_data_available = False

    def __init__(self, count: int = 0) -> None:
        self._count = count

    def count(self) -> int:
        return self._count

    def __iter__(self) -> Iterator[ResultRow]:
        return iter(())


def _empty_query(*args: object, **kwargs: object) -> _Results:
    return _Results()


def _schema_app(query_function: Any = _empty_query, **app_options: Any) -> Any:
    """Return an app over a synthetic schema with a sortable property and a served relationship type."""
    return create_app(
        query_function=query_function,
        config=app_options.pop("config", OptimadeConfig()),
        schema=served_schema(
            {"structures": ["id", "type", "nelements", "elements"], "references": ["id", "type"]},
            sortable={"structures": ["nelements"]},
        ),
        **app_options,
    )


@pytest.fixture
def structures() -> Iterator[TestClient]:
    app = create_asgi_app(adapter_from_providers([StructureEntryProvider(_entries())]))
    with TestClient(app, base_url="http://testserver", follow_redirects=False) as client:
        yield client


def _variants(text: str) -> Iterator[str]:
    """Yield ``text`` plain, percent-encoded both ways, and ``\\u``-escaped, all lowercase."""
    yield text.lower()
    yield quote(text, safe="").lower()
    yield quote(text).lower()
    yield quote(text).replace("%20", "+").lower()
    yield "".join(f"\\u{ord(character):04x}" for character in text)


def _scrubbed_body(body: bytes) -> str:
    """Return the body without its sanctioned echoes: the representation and the filter excerpt."""
    try:
        document = json.loads(body)
    except ValueError:
        return body.decode("utf-8", "replace")
    if isinstance(document, dict):
        meta = document.get("meta")
        if isinstance(meta, dict) and isinstance(meta.get("query"), dict):
            meta["query"].pop("representation", None)
        for error in document.get("errors", ()) or ():
            excerpt = (error.get("meta") or {}).pop("filter_excerpt", None)
            if excerpt is not None:
                assert len(excerpt.strip("\u2026")) <= 40 or "\\u" in excerpt, excerpt
    return json.dumps(document)


def _assert_no_echo(response: Any, expected: int) -> None:
    """Require ``expected`` status and no sentinel fragment in any header or the scrubbed body."""
    assert response.status_code == expected, response.text
    haystacks = [_scrubbed_body(response.content).lower()]
    for name, value in response.headers.items():
        if name.lower() == "location":
            # The path part of Location is checked; only its query is a sanctioned echo.
            value = value.partition("?")[0]
        haystacks.append(f"{name}: {value}".lower())
    for fragment in _FRAGMENTS:
        for variant in _variants(fragment):
            for haystack in haystacks:
                assert variant not in haystack, (fragment, haystack)


def test_the_check_detects_an_echo() -> None:
    class Seen:
        def __init__(self, body: bytes, headers: dict[str, str]) -> None:
            self.status_code = 400
            self.content = body
            self.text = body.decode()
            self.headers = headers

    with pytest.raises(AssertionError):
        _assert_no_echo(Seen(json.dumps({"errors": [{"detail": SENTINEL}]}).encode(), {}), 400)
    with pytest.raises(AssertionError):
        _assert_no_echo(Seen(b"{}", {"x-note": quote(SENTINEL)}), 400)
    with pytest.raises(AssertionError):
        _assert_no_echo(Seen(json.dumps({"detail": "Evil.Example"}, ensure_ascii=True).encode(), {}), 400)
    _assert_no_echo(Seen(json.dumps({"meta": {"query": {"representation": SENTINEL}}}).encode(), {}), 400)


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"filter": f'nelements = 1 ) "{SENTINEL}"'}, 400),  # syntax error with an excerpt
        ({"filter": SENTINEL}, 400),  # lexer error without a usable position
        ({"filter": f'nelements = "{SENTINEL}"'}, 501),  # translator: type mismatch
        ({"filter": f'last_modified > "{SENTINEL}"'}, 400),  # translator: timestamp literal
        ({"filter": f'_exmpl_evil = "{SENTINEL}"'}, 200),  # foreign-prefixed unknown property warning
        ({"response_fields": SENTINEL}, 400),
        ({"sort": SENTINEL}, 400),
        ({"include": SENTINEL}, 400),
        ({"page_limit": SENTINEL}, 400),
        ({"page_offset": SENTINEL}, 400),
        ({"_httk_as_of": SENTINEL}, 400),
        ({"response_format": SENTINEL}, 400),
    ],
)
def test_entry_listing_never_echoes_a_parameter(structures: TestClient, params: dict[str, str], expected: int) -> None:
    _assert_no_echo(structures.get("/v1/structures", params=params), expected)


def test_single_entry_parameters_and_paths_never_echo(structures: TestClient) -> None:
    _assert_no_echo(structures.get("/v1/structures/mixed", params={"dimension_slices": SENTINEL}), 400)
    _assert_no_echo(structures.get("/v1/structures/" + quote(SENTINEL, safe="")), 404)
    _assert_no_echo(structures.get("/v1/structures/" + quote("We have moved our login portal", safe="")), 200)
    _assert_no_echo(structures.get("/v1/" + quote(SENTINEL, safe="")), 404)
    _assert_no_echo(structures.get("/v1/partial_data/structures/mixed/nsites", params={"offset": SENTINEL}), 400)


def test_version_redirect_echoes_only_its_query(structures: TestClient) -> None:
    _assert_no_echo(structures.get("/structures", params={"api_hint": SENTINEL}), 400)
    response = structures.get("/structures", params={"filter": SENTINEL})
    _assert_no_echo(response, 307)
    assert response.headers["location"].startswith("/v1/structures?")


@pytest.mark.parametrize("host", [SENTINEL, "evil.example", "evil.example:8080", "[::2]"])
def test_host_header_is_never_echoed(host: str) -> None:
    with TestClient(_schema_app(), base_url="http://testserver") as client:
        response = client.get("/v1/structures", headers={"host": host})
    _assert_no_echo(response, 400)
    assert response.json()["errors"][0] == {
        "status": 400,
        "title": "Bad request",
        "detail": "The Host header of this request does not name a host this service answers for.",
        "source": {"header": "Host"},
    }


@pytest.fixture
def files_store(tmp_path: Path) -> Iterator[SqliteStore]:
    path = tmp_path / "files.sqlite"
    with SqliteStore(path, entry_records={FileEntry: FileRecord}, entry_ids=EntryIdScheme("httk.test", "1")) as store:
        store.save(FileRecord(url="data/w/out.txt", name="out.txt", size=1, sha256="a" * 64))
    with SqliteStore(path) as store:
        yield store


def test_combined_files_route_never_echoes(files_store: SqliteStore, tmp_path: Path) -> None:
    app = create_files_app(files_store, tmp_path)
    with TestClient(app, base_url="http://testserver") as client:
        _assert_no_echo(client.get("/" + quote(SENTINEL, safe="")), 404)
    assert _raw_get(app, "/w/out.txt\n")[0] == 404
    assert _raw_get(app, "/w/out.txt\x00") == (
        404,
        {"content-length": "9", "content-type": "text/plain; charset=utf-8"},
        b"Not Found",
    )


def test_combined_app_checks_host_without_a_public_url(files_store: SqliteStore, tmp_path: Path) -> None:
    derived = create_combined_app(files_store, data_path=tmp_path)
    with TestClient(derived, base_url="http://testserver") as client:
        refused = client.get("/optimade/v1/info", headers={"host": SENTINEL})
        _assert_no_echo(refused, 400)
        assert client.get("/optimade/v1/info", headers={"host": "localhost:8080"}).status_code == 200
    assert _raw_get(derived, "/optimade/v1/info\n")[0] == 404
    public = create_combined_app(files_store, data_path=tmp_path, public_base_url="https://db.example")
    with TestClient(public, base_url="http://testserver") as client:
        response = client.get("/optimade/v1/info", headers={"host": "evil.example"})
    assert response.status_code == 200
    assert "evil" not in response.text
    configured = create_combined_app(files_store, OptimadeConfig(allowed_hosts=("db.example",)), data_path=tmp_path)
    with TestClient(configured, base_url="http://testserver") as client:
        assert client.get("/optimade/v1/info", headers={"host": "db.example"}).status_code == 200
        assert client.get("/optimade/v1/info", headers={"host": "localhost"}).status_code == 400


# --- filter syntax errors ------------------------------------------------------


def _syntax_error(filter_string: str) -> dict[str, Any]:
    with pytest.raises(ParserSyntaxError) as caught:
        parse_optimade_filter(filter_string)
    error = filter_syntax_error(caught.value, filter_string)
    document: dict[str, Any] = {"detail": error.content, "source": error.source, "meta": error.meta}
    return document


def test_syntax_error_excerpt_cut_at_both_ends() -> None:
    filter_string = "a = 1 AND " * 5 + ")" + " AND b = 2" * 5
    error = _syntax_error(filter_string)
    offset = filter_string.index(")")
    assert error["detail"] == (
        f"The filter in this request is not valid OPTIMADE filter syntax (unexpected symbol at character {offset + 1})."
    )
    assert error["source"] == {"parameter": "filter"}
    meta = error["meta"]
    assert meta["filter_excerpt_title"] == FILTER_EXCERPT_TITLE
    assert FILTER_EXCERPT_TITLE == "This is the OPTIMADE filter string you provided as part of the request:"
    assert meta["filter_excerpt"] == "\u2026" + filter_string[offset - 20 : offset + 20] + "\u2026"
    assert meta["filter_excerpt"][meta["filter_excerpt_position"]] == ")"


def test_syntax_error_excerpt_at_the_start() -> None:
    filter_string = "a = = 1" + " AND b = 2" * 6
    meta = _syntax_error(filter_string)["meta"]
    assert meta["filter_excerpt"] == filter_string[:24] + "\u2026"
    assert meta["filter_excerpt_position"] == 4
    assert meta["filter_excerpt"][4] == "="


def test_syntax_error_excerpt_at_the_end() -> None:
    filter_string = "b = 2 AND " * 6
    error = _syntax_error(filter_string)
    assert "unexpected end of the filter at character" in error["detail"]
    meta = error["meta"]
    assert meta["filter_excerpt"].startswith("\u2026")
    assert not meta["filter_excerpt"].endswith("\u2026")
    assert len(meta["filter_excerpt"]) == 1 + 20 + 1


def test_syntax_error_excerpt_escapes_invisible_characters() -> None:
    filter_string = 'a = "x\x01y\x7f\x85\u2028\u202ez" ) '
    meta = _syntax_error(filter_string)["meta"]
    excerpt = meta["filter_excerpt"]
    assert excerpt == 'a = "x\\u0001y\\u007F\\u0085\\u2028\\u202Ez" ) '
    assert excerpt.isprintable()
    assert excerpt[meta["filter_excerpt_position"]] == ")"


def test_syntax_error_position_counts_across_lines() -> None:
    filter_string = "a = 1\nAND b = = 2"
    error = _syntax_error(filter_string)
    offset = filter_string.index("= =") + 2
    assert f"at character {offset + 1})." in error["detail"]
    meta = error["meta"]
    assert meta["filter_excerpt"] == "a = 1\\u000AAND b = = 2"
    assert meta["filter_excerpt"][meta["filter_excerpt_position"] :] == "= 2"


def test_lexer_error_without_a_position_has_no_excerpt() -> None:
    error = _syntax_error(SENTINEL)
    assert error["detail"] == "The filter in this request is not valid OPTIMADE filter syntax (unrecognized symbol)."
    assert error["meta"] is None


def test_unknown_parser_reason_is_generic() -> None:
    error = filter_syntax_error(ParserSyntaxError(SENTINEL, SENTINEL, 1, 1, SENTINEL), "x")
    assert (
        error.content
        == "The filter in this request is not valid OPTIMADE filter syntax (invalid syntax at character 1)."
    )


def test_syntax_error_response_shape(structures: TestClient) -> None:
    response = structures.get("/v1/structures", params={"filter": "nelements = = 1"})
    assert response.status_code == 400
    (error,) = response.json()["errors"]
    assert error["source"] == {"parameter": "filter"}
    assert error["meta"] == {
        "filter_excerpt_title": FILTER_EXCERPT_TITLE,
        "filter_excerpt": "nelements = = 1",
        "filter_excerpt_position": 12,
    }


# --- framed identifiers --------------------------------------------------------


@pytest.mark.parametrize(
    ("params", "detail"),
    [
        (
            {"response_fields": "id,evil_portal_login"},
            (
                "The response_fields parameter of this request names a property this service does not serve: "
                "'evil_portal_login'."
            ),
        ),
        (
            {"sort": "-evil_portal_login"},
            "The sort parameter of this request names a property that cannot be sorted on: 'evil_portal_login'.",
        ),
        (
            {"include": "evil_portal_login"},
            "The include parameter of this request names a relationship that is not served: 'evil_portal_login'.",
        ),
    ],
)
def test_grammar_valid_unknown_names_are_framed(params: dict[str, str], detail: str) -> None:
    with TestClient(_schema_app(baseurl="http://testserver/"), base_url="http://testserver") as client:
        response = client.get("/v1/structures", params=params)
    assert response.status_code == 400, response.text
    (error,) = response.json()["errors"]
    assert error["detail"] == detail
    assert error["source"] == {"parameter": next(iter(params))}


@pytest.mark.parametrize(
    ("filter_string", "detail"),
    [
        (
            "evil_portal_login = 1",
            "The filter in this request names a property this service does not serve: 'evil_portal_login'.",
        ),
        (
            'nelements > 1 AND references.evil_portal_login = "x"',
            # references is not served here, so the dotted name is a nested property name.
            "The filter in this request names a property this service does not serve: 'references.evil_portal_login'.",
        ),
        (
            "_httk_evil_portal = 1",
            "The filter in this request names a property this service does not serve: '_httk_evil_portal'.",
        ),
        (
            "nelements = 1 AND " + "x" * 129 + " = 1",
            "The filter in this request names a property this service does not serve.",
        ),
        ("evil_a = 1 AND evil_b = 1", "The filter in this request names a property this service does not serve."),
    ],
)
def test_filter_property_names_are_framed(structures: TestClient, filter_string: str, detail: str) -> None:
    response = structures.get("/v1/structures", params={"filter": filter_string})
    assert response.status_code == 400, response.text
    (error,) = response.json()["errors"]
    assert error["detail"] == detail
    assert error["source"] == {"parameter": "filter"}


@pytest.mark.parametrize(
    ("parameter", "value"),
    [
        ("response_fields", "Id"),
        ("response_fields", "id,elements-x"),
        ("response_fields", "a" * 129),
        ("response_fields", ",".join(["id"] * 257)),
        ("sort", "--nelements"),
        ("sort", "nelements desc"),
        ("include", "references,../x"),
    ],
)
def test_names_breaking_the_grammar_are_refused_without_the_value(parameter: str, value: str) -> None:
    with TestClient(_schema_app(baseurl="http://testserver/"), base_url="http://testserver") as client:
        response = client.get("/v1/structures", params={parameter: value})
    assert response.status_code == 400, response.text
    detail = response.json()["errors"][0]["detail"]
    assert detail.startswith(f"The {parameter} parameter of this request is not a comma-separated list of ")
    assert "'" not in detail.removesuffix("'-'.")


def test_grammar_admits_served_names() -> None:
    with TestClient(_schema_app(baseurl="http://testserver/"), base_url="http://testserver") as client:
        response = client.get(
            "/v1/structures",
            params={"response_fields": " id , nelements,,property_metadata", "sort": "-nelements", "include": ""},
        )
    assert response.status_code == 200, response.text


def test_repeated_sort_property_is_refused() -> None:
    with TestClient(_schema_app(baseurl="http://testserver/"), base_url="http://testserver") as client:
        response = client.get("/v1/structures", params={"sort": "nelements,-nelements"})
    assert response.status_code == 400
    assert response.json()["errors"][0]["detail"] == (
        "The sort parameter of this request names the same property more than once."
    )


# --- integer parameters --------------------------------------------------------


def _validated(target: str) -> Any:
    schema = served_schema({"structures": ["id", "type", "nelements"]})
    return validate_optimade_request(RawRequest(baseurl="http://localhost/", representation=target), "1.3.0", schema)


@pytest.mark.parametrize(
    "target",
    [
        "/structures?page_limit=" + "1" * 20,
        "/structures?page_limit=1_0",
        "/structures?page_limit=+5",
        "/structures?page_limit=%205%20",
        "/structures?page_limit=%D9%A5",
        "/structures?page_limit=-1",
        "/structures?page_offset=" + str(2**63),
        "/structures?page_offset=-" + str(2**63),
        "/structures?page_offset=" + "1" * 20,
        "/structures?page_offset=1_0",
        "/structures?_httk_as_of=" + str(2**63),
        "/structures?_httk_as_of=01",
        "/structures/x?dimension_slices=" + quote("d[" + "1" * 20 + "::]"),
        "/structures/x?dimension_slices=" + quote("d[" + str(2**63) + "::]"),
        "/structures/x?dimension_slices=" + quote("d[\u0661::]"),
        "/partial_data/structures/x/nelements?offset=" + str(2**63),
        "/partial_data/structures/x/nelements?offset=-1",
    ],
)
def test_integer_parameters_are_bounded_ascii_digits(target: str) -> None:
    from httk.serve.optimade import OptimadeError

    with pytest.raises(OptimadeError) as caught:
        _validated(target)
    assert caught.value.response_code == 400
    parameter = target.partition("?")[2].partition("=")[0]
    assert caught.value.source == {"parameter": parameter}
    assert parameter in caught.value.content


def test_valid_integer_parameters_keep_their_meaning() -> None:
    largest = 2**63 - 1
    assert _validated("/structures?page_limit=007").query.page_limit == 7
    assert _validated(f"/structures?page_offset={largest}").query.page_offset == largest
    assert _validated("/structures?page_offset=-5").query.page_offset == 0
    assert _validated(f"/structures?_httk_as_of={largest}").query.as_of == largest
    assert _validated(f"/partial_data/structures/x/nelements?offset={largest}").partial_data_offset == largest
    slices = _validated("/structures/x?dimension_slices=" + quote(f"d[1:{largest}:2]")).query.dimension_slices
    assert (slices["d"].start, slices["d"].stop, slices["d"].step) == (1, largest, 2)


def test_api_hint_major_has_at_most_four_digits(structures: TestClient) -> None:
    assert structures.get("/structures", params={"api_hint": "v1"}).status_code == 307
    assert structures.get("/structures", params={"api_hint": "v0001.2"}).status_code == 307
    assert structures.get("/structures", params={"api_hint": "v10000"}).status_code == 400
    assert structures.get("/structures", params={"api_hint": "v1." + "1" * 5}).status_code == 400


# --- allowed hosts -------------------------------------------------------------


@pytest.fixture
def _fresh_host_refusal_log(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(asgi, "_host_refusal_logged", [False])


@pytest.mark.usefixtures("_fresh_host_refusal_log")
def test_default_allowed_hosts_refuse_foreign_hosts_and_log_once(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="httk.serve.optimade.runtime.asgi")
    with TestClient(_schema_app(), base_url="http://testserver") as client:
        first = client.get("/v1/structures", headers={"host": "evil.example"})
        second = client.get("/v1/info", headers={"host": "evil.example:8080"})
    assert first.status_code == second.status_code == 400
    assert "warnings" not in first.json()["meta"]
    refusals = [record for record in caplog.records if "allowed_hosts" in record.getMessage()]
    assert len(refusals) == 1
    assert "evil" not in refusals[0].getMessage()


@pytest.mark.parametrize("host", ["localhost", "localhost:9999", "127.0.0.1:8080", "[::1]:8080", "LocalHost."])
def test_default_allowed_hosts_admit_loopback_names(host: str) -> None:
    with TestClient(_schema_app(), base_url="http://elsewhere") as client:
        response = client.get("/v1/structures", headers={"host": host})
    assert response.status_code == 200, response.text


def test_default_allowed_hosts_admit_the_bound_host() -> None:
    with TestClient(_schema_app(), base_url="http://bound.example:8080") as client:
        response = client.get("/v1/structures")
        assert response.status_code == 200, response.text
        assert client.get("/v1/structures", headers={"host": "other.example:8080"}).status_code == 400


def test_wildcard_allowed_hosts_admit_any_host() -> None:
    app = _schema_app(config=OptimadeConfig(allowed_hosts=("*",)))
    with TestClient(app, base_url="http://testserver") as client:
        response = client.get("/v1/info", headers={"host": "evil.example"})
    assert response.status_code == 200, response.text


def test_explicit_allowed_hosts_replace_the_defaults() -> None:
    app = _schema_app(config=OptimadeConfig(allowed_hosts=("Example.org", "api.example.org:8443", "::1")))
    with TestClient(app, base_url="http://testserver") as client:
        assert client.get("/v1/info", headers={"host": "example.org:1234"}).status_code == 200
        assert client.get("/v1/info", headers={"host": "api.example.org:8443"}).status_code == 200
        assert client.get("/v1/info", headers={"host": "[::1]"}).status_code == 200
        assert client.get("/v1/info", headers={"host": "api.example.org"}).status_code == 400
        assert client.get("/v1/info", headers={"host": "localhost"}).status_code == 400
        assert client.get("/v1/info", headers={"host": "testserver"}).status_code == 400


def test_configured_base_url_ignores_host() -> None:
    app = _schema_app(config=OptimadeConfig(allowed_hosts=()), baseurl="https://public.example/optimade")
    with TestClient(app, base_url="http://testserver") as client:
        response = client.get("/v1/info", headers={"host": "evil.example"})
    assert response.status_code == 200, response.text
    assert "evil" not in response.text


@pytest.mark.parametrize(
    "hosts",
    [("*", "example.org"), ("bad host",), ("example.org/path",), ("example.org:0",), ("ex\u00e4mple.org",), ["x"]]
    + [tuple(f"h{index}.example" for index in range(33))],
)
def test_allowed_hosts_are_validated(hosts: Any) -> None:
    with pytest.raises(ValueError):
        _schema_app(config=OptimadeConfig(allowed_hosts=hosts))


# --- routing guard, redirects and server errors --------------------------------


def _raw_scope(path: str, query_string: bytes = b"", host: bytes | None = b"localhost") -> dict[str, Any]:
    """Return an HTTP scope with an exact decoded ``path`` and raw ``query_string``."""
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": query_string,
        "headers": [(b"host", host)] if host is not None else [],
        "client": None,
        "server": ("localhost", 8080),
    }


def _raw_get(
    app: Any, path: str, raw_path: bytes | None = None, query_string: bytes = b""
) -> tuple[int, dict[str, str], bytes]:
    """Send one GET with an exact decoded ``path`` and raw query (no client-side normalization)."""
    sent: dict[str, Any] = {"headers": {}, "body": b""}

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            sent["status"] = message["status"]
            sent["headers"] = {key.decode(): value.decode() for key, value in message["headers"]}
        elif message["type"] == "http.response.body":
            sent["body"] += message.get("body", b"")

    scope = _raw_scope(path, query_string)
    scope["server"] = ("localhost", 80)
    if raw_path is not None:
        scope["raw_path"] = raw_path
    asyncio.run(app(scope, receive, send))
    return sent["status"], sent["headers"], sent["body"]


@pytest.mark.parametrize("path", ["/v1/structures\n", "/v1/info\x00", "/structures/\x1b[31m", "/v1/\x7f"])
def test_control_characters_answer_a_fixed_404(path: str) -> None:
    status, _headers, body = _raw_get(_schema_app(), path)
    assert (status, body) == (404, b"Not Found")


def test_trailing_slash_paths_are_served_without_redirects() -> None:
    app = _schema_app()
    assert _raw_get(app, "/v1/structures/")[0] == 200
    assert _raw_get(app, "/v1/info/")[0] == 200


@pytest.mark.parametrize("path", ["/structures/../info", "/structures/./x", "/../v1/info", "/a/.."])
def test_unversioned_dot_segments_are_not_redirected(path: str) -> None:
    status, headers, body = _raw_get(_schema_app(), path)
    assert status == 404
    assert "location" not in headers
    assert json.loads(body)["errors"][0]["detail"] == "Request for non-existing endpoint."


def test_unhandled_exceptions_answer_fixed_text(caplog: pytest.LogCaptureFixture) -> None:
    def explode(*args: object, **kwargs: object) -> _Results:
        raise RuntimeError(SENTINEL)

    with TestClient(_schema_app(explode, baseurl="http://testserver/"), base_url="http://testserver") as client:
        response = client.get("/v1/structures")
    _assert_no_echo(response, 500)
    assert response.json()["errors"][0]["detail"] == "Internal server error."
    assert any(record.exc_info and SENTINEL in str(record.exc_info[1]) for record in caplog.records)


# --- response warnings ---------------------------------------------------------


def test_unknown_foreign_response_fields_give_one_fixed_warning() -> None:
    with TestClient(_schema_app(baseurl="http://testserver/"), base_url="http://testserver") as client:
        response = client.get("/v1/structures", params={"response_fields": "id,_aa_evil,_bb_evil,_cc_evil"})
    assert response.status_code == 200, response.text
    assert response.json()["meta"]["warnings"] == [
        {
            "type": "warning",
            "title": "Unrecognized response field",
            "detail": (
                "One or more provider-specific response fields requested are unknown to this service and are "
                "served as null."
            ),
        }
    ]
    assert "evil" not in response.text.replace(response.json()["meta"]["query"]["representation"], "")


def test_collected_warnings_are_capped_and_interpolated_ones_generic() -> None:
    logger = logging.getLogger("httk.test.echo")

    def noisy(*args: object, **kwargs: object) -> _Results:
        for index in range(40):
            logger.warning(f"fixed warning {index}")
        return _Results()

    def interpolating(*args: object, **kwargs: object) -> _Results:
        logger.warning("saw %s", SENTINEL)
        logger.warning("saw %s too", SENTINEL)
        return _Results()

    with TestClient(_schema_app(noisy, baseurl="http://testserver/"), base_url="http://testserver") as client:
        warnings = client.get("/v1/structures").json()["meta"]["warnings"]
    assert len(warnings) == 32
    assert warnings[0]["detail"] == "fixed warning 0"

    with TestClient(_schema_app(interpolating, baseurl="http://testserver/"), base_url="http://testserver") as client:
        response = client.get("/v1/structures")
    _assert_no_echo(response, 200)
    assert response.json()["meta"]["warnings"] == [
        {
            "type": "warning",
            "detail": "The service recorded a warning while answering this request; its text is not shown.",
        }
    ]


def test_remote_provider_warnings_are_not_relayed() -> None:
    def federated(*args: object, **kwargs: object) -> _Results:
        # As httk.store.optimade.remote_query logs a remote meta.warnings[].detail.
        logging.getLogger("httk.store.optimade.remote_query").warning(SENTINEL, extra={"context": "optimade"})
        return _Results()

    with TestClient(_schema_app(federated, baseurl="http://testserver/"), base_url="http://testserver") as client:
        response = client.get("/v1/structures")
    _assert_no_echo(response, 200)
    assert response.json()["meta"]["warnings"] == [
        {
            "type": "warning",
            "title": "Federated service warning",
            "detail": "A federated OPTIMADE service reported a warning; its text is not shown.",
        }
    ]


# --- non-UTF-8 query strings -----------------------------------------------------


@pytest.fixture(params=[True, False], ids=["guarded", "unguarded"])
def query_guard(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> bool:
    """Run with the shared routing guard's UTF-8 query check on, and switched off."""
    if not request.param:
        monkeypatch.setattr("httk.serve.http._routing._is_utf8", lambda query_string: True)
    return bool(request.param)


@pytest.mark.parametrize("baseurl", [None, "https://public.example/optimade"])
@pytest.mark.parametrize(
    ("path", "expected"),
    [("/v1/info", 200), ("/v1/structures", 200), ("/structures", 307), ("/", 200), ("/missing", 404)],
)
def test_non_utf8_query_strings_do_not_raise(query_guard: bool, baseurl: str | None, path: str, expected: int) -> None:
    status, headers, _body = _raw_get(_schema_app(baseurl=baseurl), path, query_string=b"a=\xff&b=%41")
    # The shared routing guard refuses such a query; without it the app answers normally.
    assert status == (400 if query_guard else expected)
    if status == 307:
        assert headers["location"].endswith("/v1/structures?a=%FF&b=%41")


def test_non_utf8_query_strings_do_not_raise_in_the_combined_app(
    query_guard: bool, files_store: SqliteStore, tmp_path: Path
) -> None:
    app = create_combined_app(files_store, data_path=tmp_path)
    for path, expected in (("/optimade", 308), ("/optimade/files", 307), ("/optimade/v1/info", 200)):
        status, headers, _body = _raw_get(app, path, query_string=b"a=\xff")
        assert status == (400 if query_guard else expected), path
        if status in (307, 308):
            assert headers["location"].endswith("?a=%FF")


def test_request_derived_urls_never_decode_the_query() -> None:
    from starlette.requests import Request

    from httk.serve.combined.api import _redirect_to_optimade_base
    from httk.serve.optimade.runtime.asgi import _implicit_baseurl, _location_query

    def request(path: str, host: bytes | None, query: bytes = b"a=\xff") -> Request:
        return Request(_raw_scope(path, query, host))

    assert _implicit_baseurl(request("/v1/info", b"Example.ORG:8443")) == "http://example.org:8443/"
    assert _implicit_baseurl(request("/v1/info", b"[::1]:80")) == "http://[::1]/"
    # A malformed Host falls back to the address the connection was accepted on.
    assert _implicit_baseurl(request("/v1/info", b"bad host")) == "http://localhost:8080/"
    assert _implicit_baseurl(request("/v1/info", None)) == "http://localhost:8080/"
    assert _location_query({"query_string": b"a=\xff&b=%41&c=\xc3\xa4#x"}) == "?a=%FF&b=%41&c=%C3%A4%23x"
    assert _location_query({"query_string": b""}) == ""
    redirect = asyncio.run(_redirect_to_optimade_base(request("/optimade", b"localhost", b"filter=a%3D1&x=\xff")))
    assert redirect.headers["location"] == "/optimade/?filter=a%3D1&x=%FF"


# --- unversioned redirects -------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/" + quote(SENTINEL, safe=""),
        "/" + quote(SENTINEL, safe="") + "/structures",
        "/info/" + quote(SENTINEL, safe=""),
        "/links/" + quote(SENTINEL, safe=""),
        "/partial_data/" + quote(SENTINEL, safe=""),
        "/versions/" + quote(SENTINEL, safe=""),
    ],
)
def test_unknown_unversioned_paths_are_not_redirected(structures: TestClient, path: str) -> None:
    response = structures.get(path, params={"page_limit": "1"})
    _assert_no_echo(response, 404)
    assert "location" not in response.headers
    assert response.json()["errors"][0]["detail"] == "Request for non-existing endpoint."


@pytest.mark.parametrize(
    ("path", "location"),
    [
        ("/structures", "/v1/structures?page_limit=1"),
        ("/structures/mixed", "/v1/structures/mixed?page_limit=1"),
        ("/info", "/v1/info?page_limit=1"),
        ("/info/structures", "/v1/info/structures?page_limit=1"),
        ("/links", "/v1/links?page_limit=1"),
        ("/partial_data/structures/mixed/nsites", "/v1/partial_data/structures/mixed/nsites?page_limit=1"),
    ],
)
def test_known_unversioned_paths_are_redirected(structures: TestClient, path: str, location: str) -> None:
    response = structures.get(path, params={"page_limit": "1"})
    assert response.status_code == 307
    assert response.headers["location"] == location


def test_unversioned_base_and_versions_are_served(structures: TestClient) -> None:
    assert structures.get("/").status_code == 200
    assert structures.get("/versions").status_code == 200


# --- excerpt and include bounds ----------------------------------------------------


def test_escaped_excerpt_stays_within_120_characters() -> None:
    filter_string = 'a = "' + "\x01" * 50 + '" ) "' + "\x01" * 50 + '"'
    meta = _syntax_error(filter_string)["meta"]
    excerpt, position = meta["filter_excerpt"], meta["filter_excerpt_position"]
    assert len(excerpt) <= 120
    assert excerpt[position] == ")"
    # The window shrank symmetrically: cut at both ends, the same characters on either side.
    assert excerpt == "\u2026" + "\\u0001" * 9 + '" ) "' + "\\u0001" * 8 + "\u2026"


def test_unescaped_excerpt_keeps_its_forty_character_window() -> None:
    meta = _syntax_error("a = 1 AND " * 5 + ")" + " AND b = 2" * 5)["meta"]
    assert len(meta["filter_excerpt"]) == 42
    assert meta["filter_excerpt"][meta["filter_excerpt_position"]] == ")"


def test_hyphenated_include_tokens_are_refused_unless_served() -> None:
    schema = served_schema(
        {"structures": ["id", "type"], "my-things": ["id", "type"]},
        extra_entry_info={
            "my-things": {
                "description": "Custom things.",
                "properties": {
                    "id": {"description": "The id.", "type": "string"},
                    "type": {"description": "The type.", "type": "string"},
                },
            }
        },
    )
    app = create_app(query_function=_empty_query, config=OptimadeConfig(), schema=schema, baseurl="http://t/")
    with TestClient(app, base_url="http://testserver") as client:
        refused = client.get("/v1/structures", params={"include": "evil-portal-login"})
        served = client.get("/v1/structures", params={"include": "my-things"})
    assert refused.status_code == 400
    assert refused.json()["errors"][0]["detail"] == (
        "The include parameter of this request is not a comma-separated list of relationship names."
    )
    assert "evil" not in refused.text.replace(refused.json()["meta"]["query"]["representation"], "")
    assert served.status_code == 200, served.text


def test_malformed_ipv6_host_rejected_and_not_used_in_links() -> None:
    assert asgi._split_host("[::::]") is None
    assert asgi._split_host("[::1%eth0]") is None
    assert asgi._split_host("[0:0:0:0:0:0:0:1]:8080") == ("::1", 8080)

    with pytest.raises(ValueError):
        _schema_app(config=OptimadeConfig(allowed_hosts=("[::::]",)))

    with TestClient(_schema_app(config=OptimadeConfig(allowed_hosts=("*",))), base_url="http://testserver") as client:
        response = client.get("/v1/info", headers={"host": "[::::]"})
    assert response.status_code == 200
    assert "[::::]" not in response.text


def test_next_link_percent_encodes_endpoint_path() -> None:
    from httk.serve.optimade.endpoints.entries import generate_entry_endpoint_reply
    from httk.serve.optimade.model.request import ValidatedParameters, ValidatedRequest

    class _MoreResults(_Results):
        more_data_available = True

        def __iter__(self) -> Iterator[ResultRow]:
            yield ResultRow(values={"id": "r1", "type": "_httk_structures~revs"})

    request = ValidatedRequest(
        endpoint="_httk_structures~revs",
        endpoint_path="structures/id with space#frag?q/_httk_revs",
        baseurl="http://testserver/v1/",
        representation="/structures/id%20with%20space%23frag%3Fq/_httk_revs",
        version="1.3.0",
        query=ValidatedParameters(page_limit=1),
        revisions=True,
    )
    document = generate_entry_endpoint_reply(
        request,
        OptimadeConfig(),
        _MoreResults(count=1),
        data_available=2,  # type: ignore[arg-type]
    )
    next_link = document["links"]["next"]
    assert next_link.startswith("http://testserver/v1/structures/id%20with%20space%23frag%3Fq/_httk_revs?")
    assert " " not in next_link
    assert "#" not in next_link
