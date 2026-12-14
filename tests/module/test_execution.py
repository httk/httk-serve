from dataclasses import dataclass
from typing import Any

from fake_backend import FakeStore
from httk.core import EntryTypeDefinition, PropertyDefinition
from materials_fixtures import materials_schema
from starlette.testclient import TestClient

from httk.serve.optimade import create_asgi_app
from httk.serve.optimade.backend import BackendAdapter, EntrySource, execute_query
from httk.serve.optimade.schema.served import build_served_schema


@dataclass
class Row:
    sid: str
    nelements: int = 1
    extra: str = "x"


STRUCTURE_FIELDS: dict[str, Any] = {
    "type": lambda x: "structures",
    "id": lambda x: x.sid,
    "nelements": lambda x: x.nelements,
}

CALC_FIELDS: dict[str, Any] = {
    "type": lambda x: "calculations",
    "id": lambda x: x.sid,
}


def make_adapter(
    structures: list[Row], aimd: list[Row] | None = None, elastic: list[Row] | None = None
) -> BackendAdapter:
    store = FakeStore(
        rows_by_target={
            "structure-table": structures,
            "aimd-table": aimd or [],
            "elastic-table": elastic or [],
        }
    )
    return BackendAdapter(
        store=store,
        sources={
            "structures": (EntrySource(target="structure-table", fields=STRUCTURE_FIELDS),),
            "calculations": (
                EntrySource(target="aimd-table", fields=CALC_FIELDS),
                EntrySource(target="elastic-table", fields=CALC_FIELDS),
            ),
        },
        schema=materials_schema(),
    )


def rows(n: int, prefix: str = "s") -> list[Row]:
    return [Row(sid=f"{prefix}{i}") for i in range(n)]


def test_basic_query_maps_fields() -> None:
    adapter = make_adapter([Row(sid="a", nelements=2)])
    results = execute_query(adapter, ["structures"], ["id", "type", "nelements"], [], 10, 0)
    out = list(results)
    assert [d.values for d in out] == [{"id": "a", "type": "structures", "nelements": 2}]
    assert results.more_data_available is False


def test_unknown_response_fields_are_null() -> None:
    adapter = make_adapter([Row(sid="a")])
    results = execute_query(adapter, ["structures"], ["id", "type"], ["species"], 10, 0)
    out = list(results)
    assert out[0].values["species"] is None


def test_recognized_response_field_without_extractor_is_null() -> None:
    # A schema-advertised property that this source has no extractor for must be
    # served as ``null`` (OPTIMADE spec) rather than raising a server error.
    adapter = make_adapter([Row(sid="a")])
    results = execute_query(adapter, ["structures"], ["id", "type", "chemical_formula_reduced"], [], 10, 0)
    out = list(results)
    assert out[0].values["chemical_formula_reduced"] is None


def test_prefixed_field_fallback_reads_attribute() -> None:
    adapter = make_adapter([Row(sid="a", extra="hello")])
    results = execute_query(adapter, ["structures"], ["id", "type", "_httk_extra"], [], 10, 0)
    out = list(results)
    # The prefix selects the attribute; the field keeps its prefixed OPTIMADE name.
    assert out[0].values["_httk_extra"] == "hello"
    assert "extra" not in out[0].values


def test_prefixed_field_is_served_under_its_prefixed_name() -> None:
    # Served, prefixed properties without an extractor fall back to the row's attribute.
    properties = {
        name: PropertyDefinition.from_simple(name, description=name, required_response=name in {"id", "type"})
        for name in ("id", "type", "_httk_extra", "_httk_missing")
    }
    entry_type = EntryTypeDefinition("structures", "Structures.", properties)
    adapter = BackendAdapter(
        store=FakeStore(rows_by_target={"structure-table": [Row(sid="a", extra="hello")]}),
        sources={"structures": (EntrySource(target="structure-table", fields=STRUCTURE_FIELDS),)},
        schema=build_served_schema({"structures": entry_type}, {"structures": tuple(properties)}),
    )
    app = create_asgi_app(adapter, baseurl="http://testserver/")
    with TestClient(app, base_url="http://testserver") as client:
        response = client.get("/structures/a", params={"response_fields": "_httk_extra,_httk_missing"})
    assert response.status_code == 200
    attributes = response.json()["data"]["attributes"]
    assert attributes["_httk_extra"] == "hello"
    assert attributes["_httk_missing"] is None
    assert "extra" not in attributes


def test_limit_truncates_and_reports_more_data() -> None:
    adapter = make_adapter(rows(5))
    results = execute_query(adapter, ["structures"], ["id", "type"], [], 3, 0)
    out = list(results)
    assert [d.values["id"] for d in out] == ["s0", "s1", "s2"]
    assert results.more_data_available is True


def test_offset_within_first_searcher() -> None:
    adapter = make_adapter(rows(5))
    results = execute_query(adapter, ["structures"], ["id", "type"], [], 10, 2)
    out = list(results)
    assert [d.values["id"] for d in out] == ["s2", "s3", "s4"]
    assert results.more_data_available is False


def test_offset_spanning_searcher_boundary() -> None:
    adapter = make_adapter([], aimd=rows(3, "a"), elastic=rows(3, "e"))
    results = execute_query(adapter, ["calculations"], ["id", "type"], [], 10, 4)
    out = list(results)
    assert [d.values["id"] for d in out] == ["e1", "e2"]


def test_offset_sets_dummy_limit_for_sqlite() -> None:
    adapter = make_adapter(rows(5))
    execute_query(adapter, ["structures"], ["id", "type"], [], None, 2)
    searcher = adapter.store.searchers[0]  # type: ignore[attr-defined]
    assert searcher.limit == -1
    assert searcher.offset == 2


def test_limit_spanning_searcher_boundary() -> None:
    adapter = make_adapter([], aimd=rows(3, "a"), elastic=rows(3, "e"))
    results = execute_query(adapter, ["calculations"], ["id", "type"], [], 4, 0)
    out = list(results)
    assert [d.values["id"] for d in out] == ["a0", "a1", "a2", "e0"]
    assert results.more_data_available is True


def test_offset_beyond_total_returns_nothing() -> None:
    # httk v1 returned results from offset 0 in this case; the port fixes that.
    adapter = make_adapter(rows(3))
    results = execute_query(adapter, ["structures"], ["id", "type"], [], 10, 7)
    assert list(results) == []
    assert results.count() == 3


def test_count_subtracts_offsets() -> None:
    adapter = make_adapter(rows(5))
    results = execute_query(adapter, ["structures"], ["id", "type"], [], None, 2)
    assert results.count() == 5
    assert [row.values["id"] for row in results] == ["s2", "s3", "s4"]
    assert results.count() == 5


def test_count_is_pre_pagination_total() -> None:
    adapter = make_adapter(rows(5))
    results = execute_query(adapter, ["structures"], ["id", "type"], [], 2, 2)
    assert results.count() == 5
    assert [row.values["id"] for row in results] == ["s2", "s3"]
    assert results.count() == 5
    assert results.more_data_available is True


def test_zero_limit_counts_without_rows() -> None:
    adapter = make_adapter(rows(4))
    results = execute_query(adapter, ["structures"], [], [], 0, 0)
    assert results.count() == 4
    assert list(results) == []


def test_prefixed_field_without_row_attribute_is_null() -> None:
    # A schema-served prefixed property with neither an extractor nor a row
    # attribute used to raise AttributeError (an HTTP 500); it must be null.
    adapter = make_adapter([Row(sid="a")])
    results = execute_query(adapter, ["structures"], ["id", "type", "_httk_missing_prop"], [], 10, 0)
    out = list(results)
    assert out[0].values["_httk_missing_prop"] is None
