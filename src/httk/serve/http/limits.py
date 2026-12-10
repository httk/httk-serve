"""Configurable size and nesting limits for untrusted HTTP requests.

One dict-type structure carries every limit. Callers pass a partial mapping,
such as ``{"request_body_bytes": 1_048_576}``, and the omitted keys keep their
defaults. The defaults are generous for legitimate traffic and exist to bound
what a hostile client can make the server buffer or walk.

:func:`resolve_limits` is generic over the key set, so a protocol package can
define a larger structure whose defaults are a superset of
:data:`DEFAULT_HTTP_LIMITS` and resolve it with the same rules.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import TypedDict


class HttpLimits(TypedDict, total=False):
    """Limits applied by the shared HTTP layer to each request.

    Every key is optional; an omitted key takes its value from
    :data:`DEFAULT_HTTP_LIMITS`.

    ``request_body_bytes``
        Largest accepted request body in bytes, whether declared by
        ``Content-Length`` or received in chunks. A larger body answers ``413``.
    ``json_depth``
        Deepest accepted nesting of JSON arrays and objects in a request body; a
        top-level object or array is depth 1. A deeper document answers ``400``.
    """

    request_body_bytes: int
    json_depth: int


DEFAULT_HTTP_LIMITS: Mapping[str, int] = MappingProxyType(
    {
        "request_body_bytes": 16 * 1024 * 1024,
        "json_depth": 256,
    }
)
"""Default :class:`HttpLimits`: a 16 MiB request body and JSON nesting depth 256."""


def resolve_limits(limits: Mapping[str, object] | None, defaults: Mapping[str, int]) -> Mapping[str, int]:
    """Merge caller-supplied limits onto their defaults.

    :param limits: Partial limits mapping such as an :class:`HttpLimits`, or
        ``None`` to use the defaults alone.
    :param defaults: Complete mapping of every known limit key to its default value.
    :return: A read-only mapping holding every key of ``defaults``.
    :raises TypeError: If ``limits`` is not a mapping, or a value is not an ``int``
        (``bool`` included).
    :raises ValueError: If ``limits`` names a key absent from ``defaults``, or a
        value is not positive.
    """
    resolved = dict(defaults)
    if limits is None:
        return MappingProxyType(resolved)
    if not isinstance(limits, Mapping):
        raise TypeError("limits must be a mapping of limit names to integers")
    for key, value in limits.items():
        if key not in defaults:
            raise ValueError(f"unknown limit {key!r}; known limits are {sorted(defaults)}")
        if type(value) is not int:
            raise TypeError(f"limit {key!r} must be an int")
        if value <= 0:
            raise ValueError(f"limit {key!r} must be positive")
        resolved[key] = value
    return MappingProxyType(resolved)


__all__ = ["DEFAULT_HTTP_LIMITS", "HttpLimits", "resolve_limits"]
