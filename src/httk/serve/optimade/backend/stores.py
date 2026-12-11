"""Build an OPTIMADE adapter over lazy SQL-backed entry federation.

The durable layout, SQL translation, collision policy, and bounded global
pagination live in ``httk.store.backend.sql``.  This module owns only the serving
boundary: the advertised OPTIMADE schema, request-error translation, public
response-field projection, and :class:`~httk.serve.optimade.model.ResultRow`
objects consumed by the endpoint envelope code.

Imports from ``httk.store.backend.sql`` deliberately remain inside call sites.  Importing
``httk.serve.optimade`` therefore does not initialize a database backend or
load optional SQL dialects.
"""

import logging
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NoReturn, cast
from urllib.parse import quote

from httk.core import ALTERNATIVE_KIND_PATTERN, EntryTypeDefinition, RelatedEntry
from httk.core.optimade import FilterAst
from httk.core.storage import stored_property_projections
from httk.store import EntryStore, FilterTranslationError

from ..model.errors import OptimadeError, TranslatorError, translator_error_from
from ..model.request import _REQUEST_ORIGIN
from ..model.results import QueryFunction, QueryResults, ResultRow
from ..schema.served import ServedSchema, build_served_schema

if TYPE_CHECKING:
    from httk.store.backend.sql import StoredEntrySource

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _StoredQueryResults:
    """One already-bounded data-owned page exposed through QueryResults."""

    rows: tuple[ResultRow, ...]
    more_data_available: bool
    total_count: int

    def count(self) -> int:
        return self.total_count

    def __iter__(self) -> Iterator[ResultRow]:
        return iter(self.rows)


@dataclass(frozen=True, slots=True)
class StoredBackendAdapter:
    """Serve one data federation per OPTIMADE entry type.

    :param federations: Durable federations keyed by entry endpoint.
    :param schema: Schema describing the federations' served entries.
    :param data_url: Location served in place of the leading ``data`` segment
        of ``files`` entry URLs that start with ``data/``, e.g.
        ``https://example.org/files``, with the rest of the stored URL
        percent-encoded; ``None`` serves stored URLs unchanged. A root-relative
        path such as ``/files`` is made absolute per request against the
        origin of the request's response links; outside the OPTIMADE ASGI
        runtime (no request origin) it is served root-relative. Only responses are affected;
        stored entries are never modified.
    :raises ValueError: If ``data_url`` names no location or is protocol-relative.
    """

    federations: Mapping[str, Any]
    schema: ServedSchema
    data_url: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "federations", MappingProxyType(dict(self.federations)))
        if self.data_url is not None:
            data_url = self.data_url.rstrip("/")
            if not data_url:
                raise ValueError("data_url must name a location, such as https://example.org/files")
            if data_url.startswith("//"):
                raise ValueError("data_url must be an absolute URL or a root-relative path, not protocol-relative")
            object.__setattr__(self, "data_url", data_url)

    def snapshot_cutoff_ns(self, entry_type: str, now_ns: int) -> int | None:
        """Return the resolution-aware snapshot cutoff for one entry type."""
        return self.federations[entry_type].snapshot_cutoff_ns(now_ns)

    def query_function(self) -> QueryFunction:
        """Return the callback that queries the configured federations.

        :return: Query callback consumed by the OPTIMADE request engine.
        """

        def query(
            entries: list[str],
            response_fields: list[str],
            unknown_response_fields: list[str],
            page_limit: int,
            page_offset: int,
            filter_ast: FilterAst | None = None,
            *,
            as_of: int | None = None,
            sort: Sequence[tuple[str, bool]] | None = None,
            revisions: bool = False,
            alternatives: bool = False,
            immutable_id: str | None = None,
            debug: bool = False,
        ) -> QueryResults:
            del debug
            if len(entries) != 1 or entries[0] not in self.federations:
                raise TranslatorError(
                    "Stored OPTIMADE queries must target exactly one configured entry type.",
                    500,
                    "Internal server error",
                )
            entry_type = entries[0]
            federation = self.federations[entry_type]
            data_url = self.data_url if entry_type == "files" else None
            if data_url is not None and data_url.startswith("/"):
                data_url = (_REQUEST_ORIGIN.get() or "") + data_url
            limit = int(page_limit)
            offset = int(page_offset)
            try:
                public_id = _exact_id_filter(filter_ast)
                if alternatives:
                    if immutable_id is not None:
                        # immutable_id carries the composite ``<id>~<kind>``; the id part
                        # may bear a source prefix or be a non-conforming URL-safe id, so
                        # split off only the kind and pass the id through untouched. A
                        # per-group lineage id filter, when present, is that same id.
                        entry_id, _sep, kind = immutable_id.rpartition("~")
                        if not entry_id or ALTERNATIVE_KIND_PATTERN.fullmatch(kind) is None:
                            found = None
                        else:
                            group_id = public_id if public_id is not None else entry_id
                            found = federation.fetch_alternative(group_id, kind, as_of=as_of, fields=response_fields)
                        page_rows, page_relationships, total_count = _single(found, offset, limit)
                        more_data_available = False
                    else:
                        page = federation.query(
                            filter_ast,
                            sort=tuple(sort or ()),
                            offset=offset,
                            limit=limit,
                            as_of=as_of,
                            fields=response_fields,
                            alternatives=True,
                        )
                        page_rows = page.rows
                        page_relationships = page.relationships
                        more_data_available = page.more_data_available
                        total_count = page.total_count
                elif immutable_id is not None:
                    if public_id is None:
                        found = federation.fetch(immutable_id, as_of=as_of, fields=response_fields, revisions=True)
                    else:
                        found = federation.fetch_revision(public_id, immutable_id, as_of=as_of, fields=response_fields)
                    page_rows, page_relationships, total_count = _single(found, offset, limit)
                    more_data_available = False
                elif public_id is not None and offset == 0 and limit > 0:
                    found = federation.fetch(public_id, as_of=as_of, fields=response_fields, revisions=revisions)
                    page_rows, page_relationships, total_count = _single(found, offset, limit)
                    more_data_available = False
                else:
                    page = federation.query(
                        filter_ast,
                        sort=tuple(sort or ()),
                        offset=offset,
                        limit=limit,
                        as_of=as_of,
                        fields=response_fields,
                        revisions=revisions,
                    )
                    page_rows = page.rows
                    page_relationships = page.relationships
                    more_data_available = page.more_data_available
                    total_count = page.total_count
            except FilterTranslationError as error:
                raise translator_error_from(error) from error
            except Exception as error:
                _raise_stored_error(error)

            projected = tuple(
                ResultRow(
                    values=_served_url(
                        _project_public_row(
                            row,
                            entry_type,
                            response_fields,
                            unknown_response_fields,
                        ),
                        data_url,
                    ),
                    relationships=_relationships_block(related),
                )
                for row, related in zip(page_rows, page_relationships, strict=True)
            )
            return _StoredQueryResults(projected, bool(more_data_available), int(total_count))

        return query


def _single(
    found: tuple[Mapping[str, Any], Mapping[str, tuple[RelatedEntry, ...]]] | None,
    offset: int,
    limit: int,
) -> tuple[tuple[Mapping[str, Any], ...], tuple[Mapping[str, tuple[RelatedEntry, ...]], ...], int]:
    """Shape one optional ``(row, relationships)`` fetch into row/relationship tuples.

    :param found: The fetched ``(row, relationships)`` pair, or ``None`` when absent.
    :param offset: The requested page offset (a positive offset skips the single row).
    :param limit: The requested page limit (a zero limit yields no rows).
    :return: Row-aligned ``(rows, relationships, total_count)``.
    """
    if found is None:
        return (), (), 0
    if offset or limit == 0:
        return (), (), 1
    row, related = found
    return (row,), (related,), 1


def _relationships_block(
    related: Mapping[str, tuple[RelatedEntry, ...]],
) -> dict[str, list[dict[str, Any]]]:
    """Render a stored row's weak-link relationships as OPTIMADE identifiers.

    Mirrors the provider-path extractor (``backend/providers.py``): each
    :class:`~httk.core.RelatedEntry` becomes an ``{"type": ..., "id": ...,
    "description"?: ..., "role"?: ..., "label"?: ...}`` identifier (``type`` being
    the identifier's own target entry type), grouped under
    ``relationship or related_type`` (the served semantic relationship key,
    falling back to the mapping key). An empty mapping renders as an empty block.

    :param related: Weak-link relationships grouped by related entry type.
    :return: Relationship identifiers keyed by served relationship key.
    """
    block: dict[str, list[dict[str, Any]]] = {}
    for related_type, entries in related.items():
        for entry in entries:
            identifier: dict[str, Any] = {"type": entry.entry_type, "id": entry.id}
            if entry.description:
                identifier["description"] = entry.description
            if entry.role:
                identifier["role"] = entry.role
            if entry.label is not None:
                identifier["label"] = entry.label
            block.setdefault(entry.relationship or related_type, []).append(identifier)
    return block


def _exact_id_filter(filter_ast: FilterAst | None) -> str | None:
    """Return the id from the canonical exact-id AST used by single fetches."""
    if (
        filter_ast is not None
        and len(filter_ast) == 3
        and filter_ast[0] == "="
        and filter_ast[1] == ("Identifier", "id")
        and isinstance(filter_ast[2], tuple)
        and len(filter_ast[2]) == 2
        and filter_ast[2][0] == "String"
        and isinstance(filter_ast[2][1], str)
    ):
        return cast(str, filter_ast[2][1])
    return None


def _served_url(values: dict[str, Any], data_url: str | None) -> dict[str, Any]:
    """Serve a stored ``data/...`` file URL under ``data_url``, percent-encoding the rest (in place)."""
    url = values.get("url")
    if data_url is not None and isinstance(url, str) and url.startswith("data/"):
        values["url"] = f"{data_url}/{quote(url[len('data/') :], safe='/')}"
    return values


def _project_public_row(
    row: Mapping[str, Any],
    entry_type: str,
    response_fields: Sequence[str],
    unknown_response_fields: Sequence[str],
) -> dict[str, Any]:
    """Select only protocol-requested fields from one public federation row."""
    try:
        public_id = row["id"]
        row_type = row["type"]
    except KeyError as error:
        raise OptimadeError(
            "Stored entry federation returned a row without public id/type.",
            500,
            "Internal server error",
        ) from error
    if not isinstance(public_id, str) or not public_id:
        raise OptimadeError(
            "Stored entry federation returned an invalid public entry id.",
            500,
            "Internal server error",
        )
    if row_type != entry_type:
        raise OptimadeError(
            "Stored entry federation returned an entry under the wrong endpoint type.",
            500,
            "Internal server error",
        )

    result: dict[str, Any] = {name: None for name in unknown_response_fields}
    result.update({name: row.get(name) for name in response_fields})
    # id/type are required response fields, but retain the invariant even for a
    # direct query-function caller that supplies a narrower field list.
    result["id"] = public_id
    result["type"] = row_type
    return result


def _raise_stored_error(error: Exception) -> NoReturn:
    """Translate data-owned federation failures without leaking SQL details."""
    from httk.store.backend.sql import DuplicateEntryIdError

    if isinstance(error, DuplicateEntryIdError):
        public_id = getattr(error, "public_id", None)
        origins = getattr(error, "origins", ())
        origin_names = tuple(
            f"{origin.source}/{origin.backing}"
            for origin in origins
            if isinstance(getattr(origin, "source", None), str) and isinstance(getattr(origin, "backing", None), str)
        )
        # The id and internal source/backing names go to the server log only.
        if origin_names:
            _LOGGER.error(
                "duplicate public entry id %r in the stored federation (%s); run audit_duplicate_ids()",
                public_id,
                ", ".join(origin_names),
            )
        else:
            _LOGGER.error(
                "duplicate public entry id %r in the stored federation; run audit_duplicate_ids()",
                public_id,
            )
        raise OptimadeError(
            "Stored entry federation encountered a duplicate public entry id.",
            500,
            "Internal server error",
        ) from error
    raise error


def _backing_sorts(plan: Any, backing: type, name: str) -> bool:
    """Return whether ``backing`` sorts ``name`` exactly.

    A backing sorts a property through its exact stored sort mapping; a
    nullable property it does not project is NULL on all its rows and sorts
    with the other NULLs (last, in both directions).
    """
    projection = stored_property_projections(backing).get(name)
    if projection is None:
        definition = plan.definition.properties.get(name)
        return definition is not None and definition.nullable
    return projection.sort is not None


def _validate_sortable_backings(
    plans: Sequence[Any],
    entry_type: str,
    sortable: Sequence[str],
) -> None:
    """Fail adapter construction when an advertised sort cannot be exact."""
    for name in sortable:
        if name in {"id", "type", "immutable_id", "_httk_id", "_httk_kind"}:
            continue
        for plan in plans:
            for backing in plan.backings:
                if not _backing_sorts(plan, backing, name):
                    raise ValueError(
                        f"Property {name!r} is marked sortable for entry type {entry_type!r}, "
                        f"but {backing.__name__} has no exact stored sort mapping."
                    )


def _sortable_intersection(plans: Sequence[Any], property_names: Sequence[str]) -> tuple[str, ...]:
    """Return properties some backing sorts exactly and every other backing holds as NULL."""
    sortable: list[str] = []
    for name in property_names:
        if name in {"id", "type", "immutable_id", "_httk_id", "_httk_kind"}:
            sortable.append(name)
            continue
        backings = [(plan, backing) for plan in plans for backing in plan.backings]
        if all(_backing_sorts(plan, backing, name) for plan, backing in backings) and any(
            name in stored_property_projections(backing) for _plan, backing in backings
        ):
            sortable.append(name)
    return tuple(sortable)


def adapter_from_stores(
    sources: Sequence["StoredEntrySource"],
    *,
    data_url: str | None = None,
    **options: Any,
) -> StoredBackendAdapter:
    """Build a lazy store-backed adapter from durable entry sources.

    Sources with the same exact logical family are federated under one entry
    endpoint.  The data layer owns all source/backing traversal and global
    pagination; this adapter advertises the family's definition and turns only
    the returned page into OPTIMADE result rows.

    :param sources: Durable entry sources to federate by entry type.
    :param data_url: Location served in place of the leading ``data`` segment
        of ``files`` URLs that start with ``data/``, an absolute URL or a
        root-relative path (see :class:`StoredBackendAdapter`); ``None`` serves
        stored URLs unchanged.
    :param \\*\\*options: Schema options forwarded to :func:`~httk.serve.optimade.schema.served.build_served_schema`,
        e.g. ``default_includes`` (per served entry type, the served entry
        types to include by default on single-entry requests; always unioned
        with ``references``).
    :return: Lazy adapter over the supplied durable sources.
    :raises ValueError: If sources conflict, expose incomplete sort mappings,
        or ``data_url`` names no location or is protocol-relative.
    :raises TypeError: If a source is not a stored entry source.
    """
    from httk.store.backend.sql import (
        StoredEntryFederation,
        StoredEntrySource,
        StoredPropertySqlConfigurationError,
        related_property_resolver_factory,
        stored_property_sql_plan,
    )
    from httk.store.storage_layout import family_entry_type_definition

    values = tuple(sources)
    if not values:
        raise ValueError("adapter_from_stores requires at least one StoredEntrySource")
    if not all(isinstance(source, StoredEntrySource) for source in values):
        raise TypeError("adapter_from_stores sources must contain StoredEntrySource values")

    grouped: dict[str, list[Any]] = {}
    families: dict[str, type] = {}
    definitions: dict[str, EntryTypeDefinition] = {}
    plans_by_entry: dict[str, list[Any]] = {}
    served_type_names: dict[str, str] = {}
    for source in values:
        # Resolve the internal definition exactly as the plan does (the family's
        # own definition, or its registered one extended with its backings'
        # typed properties), then serve its wire form: the served definition
        # drives the plan's entry_type (now the WIRE name) and every property
        # name, projection, filter, and sort. A prefixed family MUST be planned
        # with served= set.
        layout = next((item for item in source.store.entry_layout if item.family is source.entry_family), None)
        if layout is None:
            raise StoredPropertySqlConfigurationError(
                f"entry family {source.entry_family.__name__!r} is not configured in this SqlStore"
            )
        internal = family_entry_type_definition(layout)
        plan = stored_property_sql_plan(source.store, source.entry_family, served=internal.served_form())
        entry_type = plan.entry_type
        served_type_names[internal.name] = entry_type
        existing_family = families.get(entry_type)
        if existing_family is not None and existing_family is not source.entry_family:
            raise ValueError(f"entry type {entry_type!r} is supplied by more than one logical entry family")
        existing_definition = definitions.get(entry_type)
        if existing_definition is not None and existing_definition != plan.definition:
            raise ValueError(f"stored sources for entry type {entry_type!r} use different definitions")
        families[entry_type] = source.entry_family
        definitions[entry_type] = plan.definition
        grouped.setdefault(entry_type, []).append(source)
        plans_by_entry.setdefault(entry_type, []).append(plan)

    served = {entry_type: tuple(definition.properties) for entry_type, definition in definitions.items()}
    defaults = {
        entry_type: tuple(name for name in property_names if name not in {"id", "type"})
        for entry_type, property_names in served.items()
    }
    if "sortable" not in options:
        options["sortable"] = {
            entry_type: _sortable_intersection(plans_by_entry[entry_type], property_names)
            for entry_type, property_names in served.items()
        }
    schema = build_served_schema(
        definitions,
        served,
        default_response_overrides=defaults,
        revisions=tuple(definitions),
        alternatives=tuple(definitions),
        **options,
    )
    for entry_type, plans in plans_by_entry.items():
        _validate_sortable_backings(plans, entry_type, schema.sortable_response_fields[entry_type])

    # Depth-1 related-property filtering (e.g. ``references.doi CONTAINS ...``)
    # resolves the sibling family's own ids per backing store; the factory is
    # built over every grouped plan so a filter reaches whichever served family
    # the dotted type names, restricted to the filtered row's own store.
    resolver_factory = related_property_resolver_factory([plan for plans in plans_by_entry.values() for plan in plans])
    federations = {
        entry_type: StoredEntryFederation(
            tuple(entry_sources),
            source_inventory=values,
            served_type_names=served_type_names,
            related_resolver_factory=resolver_factory,
        )
        for entry_type, entry_sources in grouped.items()
    }
    return StoredBackendAdapter(federations, schema, data_url)


def adapter_from_store(store: EntryStore, *, data_url: str | None = None, **options: Any) -> StoredBackendAdapter:
    """Build a lazy OPTIMADE adapter from every described family in one store.

    Families declared without an entry-type definition are deliberately
    ignored.  This lets application-specific records, such as DSP publication
    declarations, coexist with OPTIMADE records in one durable layout.

    :param store: Entry store whose configured layout is discovered.
    :param data_url: Location served in place of the leading ``data`` segment
        of ``files`` URLs that start with ``data/``; forwarded to
        :func:`adapter_from_stores`.
    :param \\*\\*options: Schema options forwarded to :func:`adapter_from_stores`.
    :return: Lazy adapter over all configured OPTIMADE families.
    :raises TypeError: If ``store`` does not implement :class:`EntryStore`.
    :raises ValueError: If the store contains no OPTIMADE-described family,
        or ``data_url`` names no location or is protocol-relative.
    """
    from httk.store.backend.sql import StoredEntrySource

    if not isinstance(store, EntryStore):
        raise TypeError("adapter_from_store requires an EntryStore")
    sources = tuple(
        StoredEntrySource(store, layout.family, layout.name)
        for layout in store.entry_layout
        if layout.definition_id is not None
    )
    if not sources:
        raise ValueError("store has no configured entry family with an OPTIMADE definition")
    return adapter_from_stores(sources, data_url=data_url, **options)
