"""The partial data endpoint, streaming large property values as JSON Lines.

See the OPTIMADE specification appendix "OPTIMADE JSON Lines partial data
format". A backend exposes a large or sliceable property value as a
:class:`~httk.serve.optimade.backend.partial.PartialValue`; this endpoint fetches it
in chunks of ``config.partial_data_chunk_size`` outer items and emits the
JSON Lines document, with a next-marker when more data remains.
"""

import json
from typing import Any
from urllib.parse import quote

from httk.core.optimade import FilterAst

from ..backend.partial import PartialValue
from ..model.config import OptimadeConfig
from ..model.errors import OptimadeError
from ..model.request import EndpointResponse, ValidatedRequest
from ..model.results import QueryFunction
from ..schema.served import ServedSchema


def generate_partial_data_reply(
    request: ValidatedRequest,
    config: OptimadeConfig,
    query_function: QueryFunction,
    schema: ServedSchema,
) -> EndpointResponse:
    """Produce the JSON Lines partial-data reply for one property value.

    :param request: Validated partial-data request.
    :param config: Service configuration controlling chunk size.
    :param query_function: Callback used to retrieve the entry.
    :param schema: Served schema used by the request engine.
    :return: JSON Lines response.
    :raises httk.serve.optimade.model.errors.OptimadeError: If the entry, property, or partial-data length is unavailable.
    """
    assert request.partial_data_parts is not None
    entry, entry_id, prop = request.partial_data_parts

    revisions = entry in schema.revision_endpoints
    base_entry = schema.revision_base.get(entry, entry)
    filter_ast: FilterAst | None = None
    query_kwargs: dict[str, Any] = {}
    if revisions:
        query_kwargs = {"revisions": True, "immutable_id": entry_id}
    else:
        filter_ast = ('=', ('Identifier', 'id'), ('String', entry_id))
    results = query_function([base_entry], ['id', 'type', prop], [], 1, 0, filter_ast, **query_kwargs)

    row = None
    for result in results:
        row = result
        break
    if row is None:
        raise OptimadeError("Entry not found.", 404, "Not Found")

    canonical_id = row.values.get("id")
    if not isinstance(canonical_id, str) or not canonical_id:
        # Never fall back to the request's id: it would be echoed as the entry id.
        raise OptimadeError("Partial data could not be read for this property.", 500, "Internal server error")

    value = row.values.get(prop)
    if not isinstance(value, PartialValue):
        raise OptimadeError("Property is not available as partial data.", 404, "Not Found")

    if not value.dimensions or value.dimensions[0].length is None:
        raise OptimadeError("Partial data length is not available for this property.", 501, "Not implemented")
    outer_length = value.dimensions[0].length

    offset = request.partial_data_offset
    chunk = config.partial_data_chunk_size
    if isinstance(chunk, bool) or not isinstance(chunk, int) or chunk < 1:
        raise OptimadeError("Internal error: invalid partial_data_chunk_size.", 500, "Internal server error")
    remaining_slices = tuple(slice(None) for _ in value.dimensions[1:])
    items = value.fetch((slice(offset, offset + chunk),) + remaining_slices)
    if not items and offset < outer_length:
        # PARTIAL-DATA-END here would tell the client the remaining values are null.
        raise OptimadeError("Partial data could not be read for this property.", 500, "Internal server error")

    header: dict[str, Any] = {
        "optimade-partial-data": {"format": "1.2"},
        "layout": "dense",
        "property_name": prop,
        "entry": {"id": canonical_id, "type": base_entry},
        "has_references": False,
    }
    if items:
        # returned_ranges is RECOMMENDED and cannot be expressed for an empty
        # chunk (an offset at or beyond the data produces no items).
        header["returned_ranges"] = [{"start": offset, "stop": offset + len(items) - 1, "step": 1}]

    lines = [json.dumps(header, allow_nan=False)]
    for item in items:
        lines.append(json.dumps(item, allow_nan=False))

    next_offset = offset + len(items)
    if items and next_offset < outer_length:
        quoted = f"partial_data/{quote(entry, safe='')}/{quote(canonical_id, safe='')}/{quote(prop, safe='')}"
        next_link = request.baseurl + quoted + f"?offset={next_offset}"
        lines.append(json.dumps(["PARTIAL-DATA-NEXT", [next_link]], allow_nan=False))
    else:
        lines.append(json.dumps(["PARTIAL-DATA-END", [""]], allow_nan=False))

    content = "\n".join(lines) + "\n"
    return EndpointResponse(content=content, content_type='application/jsonlines')
