from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlencode

from ..backend.partial import PartialDimension, PartialValue
from ..model.config import OptimadeConfig
from ..model.errors import OptimadeError
from ..model.request import RequestedSlice, ValidatedRequest
from ..model.results import QueryResults, ResultRow
from .meta import generate_meta

RelatedResolver = Callable[[dict[str, set[str]]], list[dict[str, Any]]]


def _relationships_block(relationships: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Build the JSON:API ``relationships`` object for a resource.

    Relationships are grouped by related entry type; each resource identifier
    object carries a ``meta`` dictionary with the ``description``, ``role``,
    and provider-prefixed ``_httk_label`` keys when present.
    """
    block: dict[str, Any] = {}
    for etype, rels in relationships.items():
        data = []
        for rel in rels:
            # The .get(..., etype) fallback is LOAD-BEARING: rel dicts from
            # older/other paths carry no "type" key and must keep rendering
            # under the block key. Do not "clean up" this fallback.
            identifier: dict[str, Any] = {"type": rel.get("type", etype), "id": rel["id"]}
            meta = {k: rel[k] for k in ("description", "role") if rel.get(k) is not None}
            if "label" in rel and rel["label"] is not None:
                meta["_httk_label"] = rel["label"]
            if meta:
                identifier["meta"] = meta
            data.append(identifier)
        block[etype] = {"data": data}
    return block


def _list_axes(
    dimensions: tuple[PartialDimension, ...],
    sliced: dict[str, RequestedSlice] | None = None,
) -> list[dict[str, Any]]:
    """Build the ``list_axes`` metadata for a partial (sliceable) property.

    One entry per declared list axis, echoing the raw requested slice for any
    axis named in ``sliced``.
    """
    axes: list[dict[str, Any]] = []
    for dimension in dimensions:
        axis: dict[str, Any] = {"dimension_name": dimension.name}
        if dimension.length is not None:
            axis["length"] = dimension.length
        axis["sliceable"] = dimension.sliceable
        if sliced is not None and dimension.name in sliced:
            requested = sliced[dimension.name]
            requested_slice: dict[str, int] = {}
            if requested.start is not None:
                requested_slice["start"] = requested.start
            if requested.stop is not None:
                requested_slice["stop"] = requested.stop
            if requested.step is not None:
                requested_slice["step"] = requested.step
            axis["requested_slice"] = requested_slice
        axes.append(axis)
    return axes


def _resolve_partial_value(
    prop: str,
    value: PartialValue,
    baseurl: str,
    row_type: str,
    row_id: str,
    dimension_slices: dict[str, RequestedSlice] | None,
) -> tuple[Any, list[dict[str, Any]] | None, dict[str, Any]]:
    """Turn a :class:`PartialValue` attribute into (value, links, metadata).

    Without a matching slice request the value is omitted (``null``) and a
    partial-data link is returned. When the request slices one or more of the
    property's axes the value is fetched inline (honouring the *inclusive* stop
    convention) and no link is returned; a 501 is raised if a requested axis is
    not sliceable.
    """
    dimensions = value.dimensions
    sliced: dict[str, RequestedSlice] = {}
    if dimension_slices:
        for dimension in dimensions:
            if dimension.name in dimension_slices:
                sliced[dimension.name] = dimension_slices[dimension.name]

    if sliced:
        slices: list[slice] = []
        for dimension in dimensions:
            if dimension.name in sliced:
                if not dimension.sliceable:
                    raise OptimadeError(
                        "Slicing is not supported for dimension: " + dimension.name, 501, "Not implemented"
                    )
                requested = sliced[dimension.name]
                start = requested.start if requested.start is not None else 0
                # The requested stop is inclusive; Python slice stop is exclusive.
                stop = (requested.stop + 1) if requested.stop is not None else dimension.length
                step = requested.step if requested.step is not None else 1
                slices.append(slice(start, stop, step))
            else:
                slices.append(slice(None))
        data = value.fetch(tuple(slices))
        return data, None, {"list_axes": _list_axes(dimensions, sliced)}

    quoted = f"partial_data/{quote(row_type, safe='')}/{quote(str(row_id), safe='')}/{quote(prop, safe='')}"
    links = [{"format": "jsonlines", "link": baseurl + quoted}]
    return None, links, {"list_axes": _list_axes(dimensions)}


def _resource_object(
    row: ResultRow,
    baseurl: str = "",
    dimension_slices: dict[str, RequestedSlice] | None = None,
    partial_data_entry: str | None = None,
    *,
    omit_nulls: bool = False,
    keep_null_fields: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Build a JSON:API resource object (attributes/id/type/relationships) from a row.

    :param row: Result row to render.
    :param baseurl: Base URL used for generated partial-data links.
    :param dimension_slices: Requested slices keyed by dimension name, for inline
        partial-data fetches.
    :param partial_data_entry: Entry type used in generated partial-data links,
        when it differs from the row's own type (revision requests).
    :param omit_nulls: Drop null-valued attributes not named in ``keep_null_fields``
        (the OPTIMADE "properties with an unknown value" default-response rule).
        Never applies to :class:`PartialValue` attributes: those are known but
        not inlined, not unknown-valued.
    :param keep_null_fields: Names exempt from omission when ``omit_nulls`` is set
        (properties whose definition is response-level ``must`` or ``always``).
    :return: JSON:API resource object.
    """
    row_id = row.values['id']
    row_type = row.values['type']
    attributes: dict[str, Any] = {}
    property_metadata: dict[str, Any] = dict(row.property_metadata)
    partial_data_links: dict[str, Any] = {}
    for key, value in row.values.items():
        if key in ('id', 'type'):
            continue
        if isinstance(value, PartialValue):
            attributes[key], links, axes_meta = _resolve_partial_value(
                key, value, baseurl, partial_data_entry or row_type, row_id, dimension_slices
            )
            if links is not None:
                partial_data_links[key] = links
            existing = property_metadata.get(key)
            merged = dict(existing) if isinstance(existing, dict) else {}
            merged.update(axes_meta)
            property_metadata[key] = merged
        else:
            if value is None and omit_nulls and key not in keep_null_fields:
                continue
            attributes[key] = value

    obj: dict[str, Any] = {
        'attributes': attributes,
        'id': row_id,
        'type': row_type,
    }
    if row.relationships:
        obj['relationships'] = _relationships_block(row.relationships)
    meta: dict[str, Any] = {}
    if property_metadata:
        meta['property_metadata'] = property_metadata
    if partial_data_links:
        meta['partial_data_links'] = partial_data_links
    if meta:
        obj['meta'] = meta
    return obj


def generate_entry_endpoint_reply(
    request: ValidatedRequest,
    config: OptimadeConfig,
    data: QueryResults,
    data_available: int | None = None,
    related_resolver: RelatedResolver | None = None,
    *,
    omit_nulls: bool = False,
    keep_null_fields: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Build a JSON:API collection response for an entry endpoint.

    :param request: Validated request controlling links and field selection.
    :param config: Service configuration for metadata and links.
    :param data: Query results for the current page.
    :param data_available: Unfiltered endpoint total for the current instant, or ``None`` to omit it.
    :param related_resolver: Optional depth-one resolver for included resources.
    :param omit_nulls: Drop null-valued attributes not named in ``keep_null_fields``.
    :param keep_null_fields: Names exempt from omission when ``omit_nulls`` is set.
    :return: JSON:API collection document.
    """
    data_part = []
    collected: dict[str, set[str]] = {}
    for row in data:
        data_part += [
            _resource_object(
                row,
                request.baseurl,
                partial_data_entry=request.endpoint if request.revisions else None,
                omit_nulls=omit_nulls,
                keep_null_fields=keep_null_fields,
            )
        ]
        for etype, rels in row.relationships.items():
            for rel in rels:
                # Collect under the identifier's own target type, not the block
                # key: with semantic relationship keys the two differ, so
                # include=<target entry type> collects targets referenced under
                # semantic keys. Today they are equal, so behavior is identical.
                t = rel.get("type", etype)
                if t in request.include_paths:
                    collected.setdefault(t, set()).add(rel["id"])

    links: dict[str, str | None]
    if data.more_data_available:
        query = request.query.as_query_dict()
        query['page_offset'] = str(request.query.page_offset + len(data_part))
        path = quote(request.endpoint_path or request.endpoint, safe="/~")
        links = {"next": request.baseurl + path + "?" + urlencode(query)}
    else:
        links = {"next": None}
    if config.schema_url is not None:
        links["describedby"] = config.schema_url

    last_id = data_part[-1]['id'] if data_part else None

    response: dict[str, Any] = {
        "links": links,
        "data": data_part,
        "meta": generate_meta(
            representation=request.representation,
            api_version=request.version,
            config=config,
            data_returned=data.count(),
            more_data_available=data.more_data_available,
            data_available=data_available,
            warnings=request.warnings or None,
            last_id=last_id,
        ),
    }

    # The OPTIMADE references include-default (include=references when the client
    # sends nothing) is honored only for single-resource replies; on a collection
    # with more than one primary resource a defaulted include is suppressed.
    # An explicit include=... always wins.
    include_defaulted = request.query.include is None
    if related_resolver is not None and collected and not (include_defaulted and len(data_part) > 1):
        response["included"] = related_resolver(collected)

    return response


def generate_single_entry_endpoint_reply(
    request: ValidatedRequest,
    config: OptimadeConfig,
    data: QueryResults,
    data_available: int | None = None,
    related_resolver: RelatedResolver | None = None,
    *,
    omit_nulls: bool = False,
    keep_null_fields: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Build a JSON:API single-resource response for an entry identifier.

    :param request: Validated request controlling links and field selection.
    :param config: Service configuration for metadata and links.
    :param data: Query results expected to contain at most one row.
    :param data_available: Unfiltered endpoint total for the current instant, or ``None`` to omit it.
    :param related_resolver: Optional depth-one resolver for included resources.
    :param omit_nulls: Drop null-valued attributes not named in ``keep_null_fields``.
    :param keep_null_fields: Names exempt from omission when ``omit_nulls`` is set.
    :return: JSON:API single-resource document.
    :raises httk.serve.optimade.model.errors.OptimadeError: If the query yields multiple rows or another page.
    """
    data_part = []
    collected: dict[str, set[str]] = {}
    for row in data:
        data_part += [
            _resource_object(
                row,
                request.baseurl,
                request.query.dimension_slices,
                request.endpoint if request.revisions else None,
                omit_nulls=omit_nulls,
                keep_null_fields=keep_null_fields,
            )
        ]
        for etype, rels in row.relationships.items():
            for rel in rels:
                # Collect under the identifier's own target type, not the block
                # key: with semantic relationship keys the two differ, so
                # include=<target entry type> collects targets referenced under
                # semantic keys. Today they are equal, so behavior is identical.
                t = rel.get("type", etype)
                if t in request.include_paths:
                    collected.setdefault(t, set()).add(rel["id"])

    single_data_part: dict[str, Any] | None
    if len(data_part) > 1:
        raise OptimadeError(
            "Unexpectedly received a data object with length > 1 for a single entry endpoint response",
            500,
            "Internal server error",
        )
    elif len(data_part) == 0:
        single_data_part = None
        ndata = 0
    else:
        single_data_part = data_part[0]
        ndata = 1

    if data.more_data_available:
        raise OptimadeError(
            "Unexpectedly received a data object with more data available for a single entry endpoint response",
            500,
            "Internal server error",
        )

    links: dict[str, str | None] = {"next": None}
    if config.schema_url is not None:
        links["describedby"] = config.schema_url

    response: dict[str, Any] = {
        "links": links,
        "data": single_data_part,
        "meta": generate_meta(
            representation=request.representation,
            api_version=request.version,
            config=config,
            data_returned=ndata,
            more_data_available=False,
            data_available=data_available,
            warnings=request.warnings or None,
        ),
    }

    if related_resolver is not None and collected:
        response["included"] = related_resolver(collected)

    return response
