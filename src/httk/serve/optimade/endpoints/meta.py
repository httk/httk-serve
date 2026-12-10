"""Build OPTIMADE response metadata and collected warning entries."""

import datetime
import logging
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from httk.core.report import active_collections

from ..model.config import OptimadeConfig

try:
    _implementation_version = version("httk-serve")
except PackageNotFoundError:  # pragma: no cover - only hit when running from a raw source tree
    _implementation_version = "0.0.0"


# Collected records known to repeat request text, keyed by logger name and
# format string, mapped to the fixed sentence sent in their place.
_KNOWN_RECORDS: dict[tuple[str, str], str] = {
    (
        "httk.store.query.optimade_filters",
        "filter references unknown property %r; treated as a property with unknown value",
    ): (
        "The filter in this request names one or more properties unknown to this service; "
        "they are treated as having unknown values."
    ),
}
# Loggers relaying text written by another service, sent only as a fixed warning.
_RELAYED_LOGGERS: dict[str, dict[str, str]] = {
    "httk.store.optimade.remote_query": {
        "type": "warning",
        "title": "Federated service warning",
        "detail": "A federated OPTIMADE service reported a warning; its text is not shown.",
    },
}
_GENERIC_WARNING = "The service recorded a warning while answering this request; its text is not shown."
_WARNINGS_MAX = 32


def _collected_warning(record: logging.LogRecord) -> dict[str, Any]:
    """Return the response warning for one collected record, never repeating request text."""
    relayed = _RELAYED_LOGGERS.get(record.name)
    if relayed is not None:
        # A remote provider's warning may reflect this request's filter back.
        return dict(relayed)
    known = _KNOWN_RECORDS.get((record.name, record.msg)) if isinstance(record.msg, str) else None
    if known is not None:
        return {"type": "warning", "detail": known}
    if not isinstance(record.msg, str) or record.args:
        # An interpolated message may hold request values; it stays in the server log.
        return {"type": "warning", "detail": _GENERIC_WARNING}
    warning: dict[str, Any] = {"type": "warning", "detail": record.msg}
    title = getattr(record, "title", None)
    if isinstance(title, str) and title:
        warning["title"] = title
    return warning


def merge_collected_warnings(json_response: dict[str, Any]) -> None:
    """Merge the innermost active report collection into response metadata.

    Only server text reaches the response. A record whose message is a
    literal string without interpolation arguments is sent as written, with
    its ``title``; a warning relayed from a federated OPTIMADE service is
    replaced by a fixed sentence, since the remote text may reflect the
    request; a known record that names request values (the store's
    unknown-filter-property warning) is replaced by a fixed sentence; any
    other record is replaced by a generic fixed warning and stays in the
    server log. Duplicates are dropped and at most 32
    entries are kept.

    :param json_response: JSON:API document whose ``meta.warnings`` is updated.
    """
    collections = active_collections()
    if not collections:
        return

    meta: dict[str, Any] = json_response.setdefault("meta", {})
    warnings = list(meta.get("warnings") or [])
    warnings.extend(_collected_warning(record) for record in collections[-1].records)

    unique_warnings: list[dict[str, Any]] = []
    seen: set[tuple[Any, Any]] = set()
    for warning in warnings:
        key = (warning.get("title") or None, warning.get("detail"))
        if key not in seen:
            seen.add(key)
            unique_warnings.append(warning)
            if len(unique_warnings) == _WARNINGS_MAX:
                break
    if unique_warnings:
        meta["warnings"] = unique_warnings
    else:
        meta.pop("warnings", None)


def generate_meta(
    *,
    representation: str,
    api_version: str,
    config: OptimadeConfig,
    data_returned: int | None = None,
    more_data_available: bool = False,
    data_available: int | None = None,
    warnings: list[dict[str, Any]] | None = None,
    last_id: str | None = None,
) -> dict[str, Any]:
    """Build the OPTIMADE response metadata object.

    :param representation: Request representation recorded in metadata.
    :param api_version: OPTIMADE version used for the response.
    :param config: Service metadata configuration.
    :param data_returned: Total data objects for the current filter query, independent of pagination.
    :param more_data_available: Whether another page is available.
    :param data_available: Total data objects available in the database for the endpoint (unfiltered).
    :param warnings: Warnings already associated with the request.
    :param last_id: Identifier of the final returned entry.
    :return: OPTIMADE metadata mapping.
    """
    implementation = {
        "name": "httk-serve",
        "version": _implementation_version,
        "homepage": "https://httk.org/",
        "source_url": "https://github.com/httk/httk-serve",
        "issue_tracker": "https://github.com/httk/httk-serve/issues",
    }
    implementation.update(config.implementation)

    meta: dict[str, Any] = {
        "query": {
            "representation": representation,
        },
        "api_version": api_version,
        "time_stamp": datetime.datetime.now(datetime.UTC).isoformat(),
        "more_data_available": more_data_available,
        "implementation": implementation,
        "provider": config.provider,
    }
    if config.schema_url is not None:
        meta['schema'] = config.schema_url
    if config.database is not None:
        meta['database'] = config.database
    if config.request_delay is not None:
        meta['request_delay'] = config.request_delay
    if data_returned is not None:
        meta['data_returned'] = data_returned
    if data_available is not None:
        meta['data_available'] = data_available
    if warnings:
        meta['warnings'] = warnings
    if last_id is not None:
        meta['last_id'] = last_id
    return meta
