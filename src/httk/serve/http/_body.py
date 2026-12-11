"""Neutral bounded request-body reading and strict JSON parsing for the httk-serve applications.

Both helpers raise errors whose text is fixed server text: it never contains a
value taken from the request, so a caller may place it in a response.
"""

import json
import math
import re
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any

from starlette.requests import ClientDisconnect

from .identifiers import is_json_encodable_text

_CONTENT_LENGTH = re.compile(r"[0-9]{1,20}")
"""A ``Content-Length`` value: decimal digits only, without sign, space or separator."""

_BODY_TOO_LARGE = "request body exceeds the size limit"
_BODY_INCOMPLETE = "request body was not received completely"
BODY_NOT_JSON = "request body must be valid UTF-8 JSON"
"""The detail of a body that is not JSON at all, as opposed to JSON beyond a bound."""
_BODY_TOO_DEEP = "request body nests deeper than the limit"
_BODY_NON_FINITE = "request body must not contain non-finite numbers"
_BODY_SURROGATE = "request body must not contain unpaired surrogates"


class InvalidJson(ValueError):
    """Carry the fixed detail of a strict JSON parsing failure; ``str(error)`` is that detail."""


def _reject_constant(_name: str) -> float:
    """Reject the ``NaN``, ``Infinity`` and ``-Infinity`` literals Python's parser accepts."""
    raise InvalidJson(_BODY_NON_FINITE)


def _finite_float(text: str) -> float:
    """Parse a JSON number, rejecting one that overflows to infinity such as ``1e400``."""
    value = float(text)
    if not math.isfinite(value):
        raise InvalidJson(_BODY_NON_FINITE)
    return value


_SURROGATE_ESCAPE = re.compile(r"\\u[dD][89a-fA-F]")
"""A ``\\uD800``-``\\uDFFF`` escape, the only way a decoded UTF-8 text can yield a surrogate."""

_CONTAINERS = (dict, list)
_SMALL = 8
"""Containers up to this size are scanned directly, larger ones are first classified by member type."""


def _check_json_document(document: object, max_depth: int, *, check_text: bool) -> None:
    """Enforce the nesting limit and, when asked, reject lone surrogates in every string and key.

    The walk is iterative and breadth-first, one nesting level at a time, so
    it cannot exhaust the interpreter stack. A top-level object or array is at
    depth 1. Each container's member types are classified with C-level
    builtins first, so arrays and objects of scalars cost no per-member Python
    work beyond that classification.

    :param document: Parsed JSON document.
    :param max_depth: Deepest accepted nesting of arrays and objects.
    :param check_text: Whether to check strings and keys for lone surrogates.
    :raises InvalidJson: If the document is too deep or holds a lone surrogate.
    """
    texts: list[str] = []
    level: list[Any] = [document] if type(document) in _CONTAINERS and document else []
    if type(document) is str:
        texts.append(document)
    depth = 1
    while level:
        deeper: list[Any] = []
        for value in level:
            if type(value) is dict:
                if check_text:
                    texts.extend(value)
                members: Any = value.values()
            else:
                members = value
            if len(members) > _SMALL:
                kinds = set(map(type, members))
                if check_text and str in kinds:
                    texts.extend([member for member in members if type(member) is str])
                if dict in kinds or list in kinds:
                    if depth >= max_depth:
                        raise InvalidJson(_BODY_TOO_DEEP)
                    deeper.extend([member for member in members if type(member) in _CONTAINERS and member])
                continue
            for member in members:
                kind = type(member)
                if kind is dict or kind is list:
                    if depth >= max_depth:
                        raise InvalidJson(_BODY_TOO_DEEP)
                    if member:
                        deeper.append(member)
                elif kind is str and check_text:
                    texts.append(member)
        level = deeper
        depth += 1
    if check_text and not is_json_encodable_text("".join(texts)):
        raise InvalidJson(_BODY_SURROGATE)


def body_media_type(scope: Mapping[str, Any]) -> str | None:
    """Return the lowercase media type of a request body, ``""`` without one, or ``None`` for several.

    The raw ASGI header names are compared case-insensitively, since ASGI does
    not require servers to lowercase them, and a request carrying more than one
    ``Content-Type`` field gets ``None`` rather than being parsed by whichever
    field comes first.

    :param scope: The request's ASGI scope.
    :return: The media type without parameters, ``""``, or ``None``.
    """
    values = [
        value
        for name, value in scope.get("headers", ())
        if isinstance(name, bytes) and isinstance(value, bytes) and name.lower() == b"content-type"
    ]
    if len(values) > 1:
        return None
    return values[0].decode("latin-1").split(";", 1)[0].strip().lower() if values else ""


def parse_strict_json(
    content: bytes,
    max_depth: int,
    *,
    object_pairs_hook: Callable[[list[tuple[str, Any]]], Any] | None = None,
) -> Any:
    """Decode a strict UTF-8 JSON request body.

    Strict UTF-8 decoding rejects encoded surrogates, so a lone surrogate can
    only come from a ``\\u`` escape; strings and keys are checked only when the
    text holds a candidate escape.

    :param content: Complete request body.
    :param max_depth: Deepest accepted nesting of arrays and objects.
    :param object_pairs_hook: Optional hook passed to :func:`json.loads`.
    :return: The parsed document.
    :raises InvalidJson: If the body is not strict UTF-8 JSON within the limits.
    """
    try:
        text = content.decode("utf-8")
        document = json.loads(
            text,
            object_pairs_hook=object_pairs_hook,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
    except InvalidJson:
        raise
    except RecursionError as error:
        raise InvalidJson(_BODY_TOO_DEEP) from error
    except (UnicodeDecodeError, ValueError) as error:
        raise InvalidJson(BODY_NOT_JSON) from error
    _check_json_document(document, max_depth, check_text=_SURROGATE_ESCAPE.search(text) is not None)
    return document


BODY_LENGTH_INVALID = "Content-Length must be a decimal byte count"
"""The detail of a ``Content-Length`` that is not decimal digits only."""


class BodyRejected(ValueError):
    """A request body refused before or while it was read; ``str(error)`` is the fixed detail.

    :param detail: Fixed detail text.
    :param status: HTTP status suggested for the response: ``400`` for a
        malformed or incomplete body, ``413`` for one over the size limit.
    """

    def __init__(self, detail: str, *, status: int = 400) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status = status


async def read_bounded_body(stream: AsyncIterator[bytes], content_length: str | None, limit: int) -> bytes:
    """Read a request body of at most ``limit`` bytes.

    A declared ``Content-Length`` must be decimal digits only and within the
    limit before anything is read; the stream is then counted chunk by chunk,
    so a chunked body is bounded too. The stream is not iterated when the
    declared length is refused.

    :param stream: The request body stream, such as Starlette's ``request.stream()``.
    :param content_length: The request's combined ``Content-Length`` value, if sent.
    :param limit: Largest accepted body in bytes.
    :return: The complete body.
    :raises BodyRejected: If the declared or received body is malformed,
        incomplete, or over the limit.
    """
    expected_length: int | None = None
    if content_length is not None:
        if _CONTENT_LENGTH.fullmatch(content_length) is None:
            raise BodyRejected(BODY_LENGTH_INVALID)
        expected_length = int(content_length)
        if expected_length > limit:
            raise BodyRejected(_BODY_TOO_LARGE, status=413)
    chunks: list[bytes] = []
    received = 0
    try:
        async for chunk in stream:
            received += len(chunk)
            if received > limit:
                raise BodyRejected(_BODY_TOO_LARGE, status=413)
            if expected_length is not None and received > expected_length:
                raise BodyRejected(BODY_LENGTH_INVALID)
            chunks.append(chunk)
    except ClientDisconnect as error:
        raise BodyRejected(_BODY_INCOMPLETE) from error
    if expected_length is not None and received < expected_length:
        raise BodyRejected(_BODY_INCOMPLETE)
    return b"".join(chunks)
