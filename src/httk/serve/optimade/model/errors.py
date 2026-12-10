import logging
import re
from collections.abc import Mapping
from typing import Any

from httk.store import FilterTranslationError

_LOGGER = logging.getLogger(__name__)


class OptimadeError(Exception):
    """Represent an OPTIMADE response error.

    The response's ``detail`` is ``longmsg`` when given, otherwise
    ``message``. ``source`` and ``meta`` become the JSON:API error object's
    members of the same names. Every value placed in a response must be
    server text: request values are not repeated, except where a caller
    frames an audited excerpt as coming from the request.

    :param message: Short error detail used as the exception message.
    :param response_code: HTTP status code returned to the client.
    :param response_message: HTTP status title returned to the client.
    :param longmsg: Optional longer error detail returned in the response.
    :param source: Optional JSON:API error ``source`` object, e.g.
        ``{"parameter": "filter"}``.
    :param meta: Optional JSON:API error ``meta`` object.
    """

    def __init__(
        self,
        message: str,
        response_code: int,
        response_message: str,
        longmsg: str | None = None,
        *,
        source: Mapping[str, str] | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.response_code = response_code
        self.response_msg = response_message
        self.content = longmsg if longmsg is not None else message
        self.source = dict(source) if source is not None else None
        self.meta = dict(meta) if meta is not None else None


class TranslatorError(OptimadeError):
    """Represent a filter translation failure with an HTTP response contract.

    :param message: Short error detail used as the exception message.
    :param response_code: HTTP status code returned to the client.
    :param response_message: HTTP status title returned to the client.
    :param longmsg: Optional longer error detail returned in the response.
    :param category: The neutral :class:`~httk.store.FilterTranslationError`
        category the failure was classified from, when it came from one.
    :param source: Optional JSON:API error ``source`` object.
    """

    def __init__(
        self,
        message: str,
        response_code: int,
        response_message: str,
        longmsg: str | None = None,
        *,
        category: str | None = None,
        source: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message, response_code, response_message, longmsg, source=source)
        self.category = category


# HTTP status, title and fixed detail for each neutral filter-translation
# failure category reported by httk.store. OPTIMADE reports differing value
# types as 501 (no type conversion), but an uninterpretable value such as a
# non-RFC 3339 timestamp as 400. The store's own message is never sent: it may
# repeat property names and literals from the request.
_CATEGORY_RESPONSE: dict[str, tuple[int, str, str]] = {
    "unrecognized-property": (
        400,
        "Bad request",
        "The filter in this request names a property this service does not serve.",
    ),
    "invalid-value": (
        400,
        "Bad request",
        "A value in the filter of this request cannot be interpreted for the property it is compared with.",
    ),
    "type-mismatch": (
        501,
        "Not implemented",
        "A value in the filter of this request does not have the type of the property it is compared with.",
    ),
    "not-implemented": (
        501,
        "Not implemented",
        "The filter in this request uses a construct this service does not implement.",
    ),
    "internal": (500, "Internal server error.", "The filter in this request could not be translated."),
}
_TIMESTAMP_DETAIL = "A timestamp literal in the filter of this request is not RFC 3339."
# OPTIMADE asks a 501 to name the unsupported construct. The store's messages
# name it among request values, so a closed table classifies them by their
# fixed wording into fixed construct names; nothing of the message is sent.
# More specific prefixes come first.
_NOT_IMPLEMENTED_CONSTRUCTS: tuple[tuple[str, str], ...] = (
    ("The boolean property shorthand", "the boolean property shorthand; compare explicitly, e.g. name = TRUE"),
    ("Correlated (zip) filters", "correlated (zip) filters on these properties"),
    ("Filtering on dictionary properties", "filtering on dictionary properties"),
    ("Filtering on relationship ", "this filter on a relationship"),
    ("Ordering comparisons on relationship ids", "ordering comparisons on relationship ids"),
    ("HAS queries with non-equal operators", "HAS with operators other than ="),
    ("LENGTH comparisons with non-constant", "LENGTH with a right-hand side that is not a constant"),
    ("LENGTH comparison can only be done with Numbers", "LENGTH with a right-hand side that is not a number"),
    ("Boolean values only support", "comparing boolean values with operators other than = and !="),
    ("Constant vs. Constant", "comparisons between two constants"),
    ("Identifier vs. Identifier string", "string matching between two properties"),
    ("Identifier vs. Identifier", "comparisons between two properties"),
)
# A stored-property projection that forwards an operator it cannot compare;
# the operator comes from the parser's closed vocabulary.
_STORED_OPERATOR_RE = re.compile(r"stored-property comparison operator '([A-Z_]{1,16})' is not implemented")
_STORED_OPERATORS = frozenset(
    {
        "IS_KNOWN",
        "IS_UNKNOWN",
        "HAS",
        "HAS_ALL",
        "HAS_ANY",
        "HAS_ONLY",
        "LENGTH",
        "HAS_ZIP_ALL",
        "HAS_ZIP_ANY",
        "HAS_ZIP_ONLY",
    }
)


def _not_implemented_construct(message: str) -> str | None:
    """Return the fixed name of the construct a store not-implemented message reports, if it is known."""
    if "with correlated (zip) values is not implemented" in message:
        return "correlated (zip) filters on this property"
    for prefix, construct in _NOT_IMPLEMENTED_CONSTRUCTS:
        if message.startswith(prefix):
            return construct
    if message.startswith("Filtering on property "):
        return "this operator on this property"
    match = _STORED_OPERATOR_RE.match(message)
    if match is not None and match.group(1) in _STORED_OPERATORS:
        operator = match.group(1).replace("_", " ")
        return (
            f"the {operator} operator on this stored property (its StoredPropertyProjection query "
            "callback must handle it rather than forward it to compare())"
        )
    return None


def translator_error_from(error: FilterTranslationError) -> TranslatorError:
    """Wrap a neutral :class:`~httk.store.FilterTranslationError` for HTTP output.

    The response detail is a fixed sentence chosen by the error's category,
    refined from a closed table for timestamp literals and, as OPTIMADE asks
    of a ``501``, for the name of an unsupported construct. The store's
    message and ``detail``, which may repeat request text, are only logged at
    debug level.

    :param error: Neutral filter translation failure to classify.
    :return: A translated error carrying the corresponding HTTP status.
    """
    category = error.category if error.category in _CATEGORY_RESPONSE else "internal"
    response_code, response_message, detail = _CATEGORY_RESPONSE[category]
    # The store's timestamp messages share this fixed prefix; it selects the
    # fixed sentence only, and no part of the message is sent.
    if category == "invalid-value" and str(error).startswith("Timestamp filter value"):
        detail = _TIMESTAMP_DETAIL
    elif category == "not-implemented":
        construct = _not_implemented_construct(str(error))
        if construct is not None:
            detail = detail[:-1] + ": " + construct + "."
    if _LOGGER.isEnabledFor(logging.DEBUG):
        _LOGGER.debug("filter translation failed (%s): %r", error.category, str(error), extra={"context": "optimade"})
    return TranslatorError(detail, response_code, response_message, category=category, source={"parameter": "filter"})
