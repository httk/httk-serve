"""Build echo-safe OPTIMADE errors for client filters.

A refusal of a filter never repeats the filter in its ``detail``. A syntax
error carries a short excerpt of the filter around the error position in the
error's ``meta``, under a fixed title stating that it is the client's own
filter; a property-name refusal names the property, single-quoted, in a
sentence stating that the name comes from the request.
"""

import unicodedata
from collections.abc import Iterator
from typing import Any

from httk.core.optimade import FilterAst, ParserSyntaxError

from ..model.errors import OptimadeError
from ..schema.served import _RELATIONSHIPS_ROOT, ServedSchema
from .validate import _PROPERTY_NAME_RE

FILTER_EXCERPT_TITLE = "This is the OPTIMADE filter string you provided as part of the request:"
"""The fixed ``meta.filter_excerpt_title`` of a filter syntax error."""

# The excerpt shows at most this many filter characters on each side of the
# error (the error character counts on the after side), and the escaped
# excerpt, ellipses included, is at most _EXCERPT_LENGTH_MAX characters long.
_EXCERPT_HALF = 20
_EXCERPT_LENGTH_MAX = 120
_ELLIPSIS = "\u2026"  # HORIZONTAL ELLIPSIS
# Unicode categories shown as escapes in an excerpt: controls (C0, DEL, C1),
# format characters (including bidirectional overrides), line and paragraph
# separators, and lone surrogates.
_ESCAPED_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Cs"})
# A filter property name is named in a refusal only up to this length.
_NAME_LENGTH_MAX = 128

# Fixed reasons for the parser's closed ``ParserSyntaxError.info`` vocabulary.
_SYNTAX_REASONS = {
    "unexpected end of input": "unexpected end of the filter",
    "unexpected symbol": "unexpected symbol",
    "unrecognized symbol": "unrecognized symbol",
    "filter too long or too deeply nested": "the filter is too long or too deeply nested",
    "unsupported or invalid filter construct": "unsupported or invalid filter construct",
    "zip value tuple width differs from the number of properties": (
        "a correlated value tuple does not have one value per property"
    ),
}
_GENERIC_SYNTAX_REASON = "invalid syntax"
_FILTER_SOURCE = {"parameter": "filter"}


def _visible(text: str) -> str:
    """Return ``text`` with every invisible or line-breaking character replaced by its ``\\uXXXX`` escape."""

    def escaped(character: str) -> Iterator[str]:
        if unicodedata.category(character) not in _ESCAPED_CATEGORIES:
            yield character
            return
        code = ord(character)
        if code > 0xFFFF:
            code -= 0x10000
            yield f"\\u{0xD800 + (code >> 10):04X}\\u{0xDC00 + (code & 0x3FF):04X}"
        else:
            yield f"\\u{code:04X}"

    return "".join(piece for character in text for piece in escaped(character))


def _error_offset(filter_string: str, line: object, pos: object) -> int | None:
    """Return the 0-based offset of a parser error in ``filter_string``, or ``None`` when unusable.

    The parser numbers lines from 1 as :meth:`str.splitlines` splits them and
    characters within a line from 1; line 0 or position 0 means it could not
    place the error.
    """
    if (
        isinstance(line, bool)
        or isinstance(pos, bool)
        or not isinstance(line, int)
        or not isinstance(pos, int)
        or line < 1
        or pos < 1
    ):
        return None
    lines = filter_string.splitlines(True)
    if line > len(lines) or pos > len(lines[line - 1]):
        return None
    return sum(len(text) for text in lines[: line - 1]) + pos - 1


def _excerpt(filter_string: str, offset: int, half: int) -> tuple[str, int]:
    """Return the escaped excerpt of ``filter_string`` around ``offset`` and the error's index in it.

    :param filter_string: The filter the client sent.
    :param offset: 0-based index of the error character in the filter.
    :param half: Filter characters shown on each side; the error character
        counts on the after side, and at least it is shown.
    :return: The excerpt, with ``…`` marking a cut at either end, and the
        0-based index of the error character in it.
    """
    start = max(0, offset - half)
    end = min(len(filter_string), offset + max(half, 1))
    lead = (_ELLIPSIS if start > 0 else "") + _visible(filter_string[start:offset])
    excerpt = lead + _visible(filter_string[offset:end]) + (_ELLIPSIS if end < len(filter_string) else "")
    return excerpt, len(lead)


def filter_syntax_error(error: ParserSyntaxError, filter_string: str) -> OptimadeError:
    """Return the ``400`` for a filter the parser rejects, without repeating the filter in its detail.

    The detail is a fixed sentence holding a reason from a closed set and,
    when the parser placed the error, its 1-based character position. The
    error's ``meta`` then holds ``filter_excerpt_title`` (fixed text saying
    the excerpt is the client's own filter), ``filter_excerpt`` (at most 40
    characters of the filter around the error, with ``…`` marking a cut at
    either end and invisible characters shown as ``\\uXXXX`` escapes; the
    window shrinks around the error until the excerpt is at most 120
    characters long) and
    ``filter_excerpt_position`` (the 0-based index of the error character in
    the excerpt).

    :param error: The parser's syntax error; only its ``info``, ``line`` and ``pos`` are used.
    :param filter_string: The filter the client sent.
    :return: The error to answer with.
    """
    info = error.info
    reason = _SYNTAX_REASONS.get(info, _GENERIC_SYNTAX_REASON) if isinstance(info, str) else _GENERIC_SYNTAX_REASON
    offset = _error_offset(filter_string, error.line, error.pos)
    if offset is None:
        detail = f"The filter in this request is not valid OPTIMADE filter syntax ({reason})."
        return OptimadeError(detail, 400, "Bad request", source=_FILTER_SOURCE)
    detail = f"The filter in this request is not valid OPTIMADE filter syntax ({reason} at character {offset + 1})."
    # Shrink the window symmetrically until the escaped excerpt fits; one
    # character, escaped to at most 12, always does.
    excerpt, position = next(
        (excerpt, position)
        for excerpt, position in (_excerpt(filter_string, offset, half) for half in range(_EXCERPT_HALF, -1, -1))
        if len(excerpt) <= _EXCERPT_LENGTH_MAX
    )
    meta: dict[str, Any] = {
        "filter_excerpt_title": FILTER_EXCERPT_TITLE,
        "filter_excerpt": excerpt,
        "filter_excerpt_position": position,
    }
    return OptimadeError(detail, 400, "Bad request", source=_FILTER_SOURCE, meta=meta)


def framed_property_error(sentence: str, name: str | None) -> OptimadeError:
    """Return a ``400`` whose detail names a filter property, framed as coming from the request.

    ``name`` is a lexed filter identifier (lowercase letters, digits and
    underscores, dot-separated); it is named single-quoted after
    ``sentence`` only when it is at most 128 characters long.

    :param sentence: Fixed sentence stating that the filter of the request names the property.
    :param name: The property name, or ``None`` when it cannot be named.
    :return: The error to answer with.
    """
    if not isinstance(name, str) or len(name) > _NAME_LENGTH_MAX or _PROPERTY_NAME_RE.fullmatch(name) is None:
        return OptimadeError(sentence + ".", 400, "Bad request", source=_FILTER_SOURCE)
    return OptimadeError(f"{sentence}: '{name}'.", 400, "Bad request", source=_FILTER_SOURCE)


def unrecognized_filter_property(node: FilterAst, endpoint: str, schema: ServedSchema) -> str | None:
    """Return the only filter property name ``endpoint`` does not serve, or ``None``.

    The store reports an unrecognized property without saying which one in a
    form fit for a response, so the name is recovered from the parsed filter:
    every identifier is compared with the served properties of its entry type
    (a depth-1 relationship identifier with its related type's), skipping
    unknown names with a foreign provider prefix, which match nothing rather
    than fail, and the ``_httk_relationships`` extension. Only a single
    candidate is named; with none or several, ``None``.

    :param node: Parsed client filter.
    :param endpoint: Served entry type the filter targets.
    :param schema: Served schema.
    :return: The unrecognized property name, or ``None``.
    """
    candidates: set[str] = set()
    stack: list[object] = [node]
    while stack:
        item = stack.pop()
        if not isinstance(item, tuple) or not item:
            continue
        if item[0] == "Identifier":
            names = item[1:]
            if not names or not all(isinstance(name, str) for name in names) or names[0] == _RELATIONSHIPS_ROOT:
                continue
            entry = endpoint
            if len(names) > 1 and names[0] in schema.all_entries:
                entry, names = names[0], names[1:]
            key = ".".join(names)
            if key in schema.properties_by_entry.get(entry, ()):
                continue
            if key.startswith("_") and not key.startswith(schema.recognized_prefixes):
                continue
            candidates.add(key)
            continue
        # Visit every element: a correlated HAS holds its identifiers in an untagged tuple.
        stack.extend(reversed(item))
    return candidates.pop() if len(candidates) == 1 else None
