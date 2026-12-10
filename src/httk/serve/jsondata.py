"""Protocol-neutral JSON value model shared across httk serving protocols.

This module owns the recursive JSON data model used by every protocol
implementation in :mod:`httk.serve`, together with the deep freeze/thaw pair
that converts between ordinary caller-owned JSON containers and an immutable
snapshot representation.

:data:`httk.serve.http.JsonDocument` is a deliberately laxer alias
(``Mapping[str, object]``) for a single JSON object accepted by the GET-app
factories, whereas :data:`JsonValue` here models an arbitrary JSON value
recursively. The two are intentionally distinct and neither is defined in
terms of the other.
"""

from collections.abc import Iterator, Mapping
from math import isfinite
from types import MappingProxyType
from typing import cast

type JsonScalar = str | int | float | bool | None
"""A JSON scalar -- string, number, boolean, or null."""

type JsonValue = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]
"""An arbitrary JSON value modelled with ordinary mutable containers."""

type FrozenJsonValue = JsonScalar | tuple["FrozenJsonValue", ...] | Mapping[str, "FrozenJsonValue"]
"""An immutable JSON value snapshot.

The mapping arm is typed as :class:`~collections.abc.Mapping` so a plain
mutable :class:`dict` satisfies it statically, while :func:`freeze_json`
guarantees a :class:`~types.MappingProxyType` at runtime. This static/runtime
gap is intentional and is not closed here.
"""


def _freeze_scalar(value: object) -> bool:
    """Report whether a value is a JSON scalar, rejecting non-finite floats and non-JSON values.

    :param value: Candidate JSON value.
    :return: ``True`` for a scalar, ``False`` for a mapping, list, or tuple container.
    :raises TypeError: If ``value`` is neither a JSON scalar nor a supported container.
    :raises ValueError: If ``value`` is a non-finite float.
    """
    if isinstance(value, float) and not isfinite(value):
        raise ValueError("JSON floats must be finite")
    if value is None or isinstance(value, str | int | float | bool):
        return True
    if isinstance(value, Mapping | list | tuple):
        return False
    raise TypeError(f"Expected a JSON-compatible value, got {type(value).__name__}")


class _FreezeFrame:
    """One container being frozen: its source, child iterator, output and pending key."""

    __slots__ = ("children", "key", "output", "source")

    def __init__(self, source: object) -> None:
        self.source = source
        self.key: str | None = None
        if isinstance(source, Mapping):
            self.children: Iterator[tuple[object, object]] = iter(source.items())
            self.output: dict[str, FrozenJsonValue] | list[FrozenJsonValue] = {}
        else:
            assert isinstance(source, list | tuple)
            self.children = ((None, child) for child in source)
            self.output = []

    def add(self, child: FrozenJsonValue) -> None:
        """Append a frozen child under the pending key or at the end."""
        if isinstance(self.output, dict):
            assert self.key is not None
            self.output[self.key] = child
        else:
            self.output.append(child)

    def frozen(self) -> FrozenJsonValue:
        """Return the immutable form of the completed container."""
        if isinstance(self.output, dict):
            return MappingProxyType(self.output)
        return tuple(self.output)


def freeze_json(value: object) -> FrozenJsonValue:
    """Freeze a JSON-compatible value without retaining caller-owned containers.

    The walk is iterative, so arbitrarily deep values do not exhaust the
    interpreter stack.

    :param value: JSON-compatible value to copy into an immutable representation.
    :return: An immutable JSON-compatible value.
    :raises TypeError: If ``value`` is not JSON-compatible.
    :raises ValueError: If a floating-point value is non-finite, or a container
        contains itself.
    """
    if _freeze_scalar(value):
        return cast("JsonScalar", value)
    stack = [_FreezeFrame(value)]
    active = {id(value)}
    while True:
        frame = stack[-1]
        entry = next(frame.children, None)
        if entry is None:
            stack.pop()
            active.discard(id(frame.source))
            frozen = frame.frozen()
            if not stack:
                return frozen
            stack[-1].add(frozen)
            continue
        key, child = entry
        if isinstance(frame.output, dict):
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings")
            frame.key = key
        if _freeze_scalar(child):
            frame.add(cast("JsonScalar", child))
            continue
        if id(child) in active:
            raise ValueError("JSON values must not contain themselves")
        active.add(id(child))
        stack.append(_FreezeFrame(child))


def thaw_json(value: FrozenJsonValue) -> JsonValue:
    """Return an independent ordinary JSON value from an immutable snapshot.

    The walk is iterative, so arbitrarily deep values do not exhaust the
    interpreter stack.

    :param value: Immutable JSON-compatible value to copy.
    :return: Plain JSON-compatible lists and dictionaries.
    :raises ValueError: If a container contains itself.
    """
    if not isinstance(value, Mapping | tuple):
        return value
    root: dict[str, JsonValue] | list[JsonValue] = {} if isinstance(value, Mapping) else []
    stack: list[tuple[object, Iterator[tuple[str | None, object]], dict[str, JsonValue] | list[JsonValue]]] = [
        (value, _thaw_children(value), root)
    ]
    active = {id(value)}
    while stack:
        source, children, output = stack[-1]
        entry = next(children, None)
        if entry is None:
            stack.pop()
            active.discard(id(source))
            continue
        key, child = entry
        if isinstance(child, Mapping | tuple):
            if id(child) in active:
                raise ValueError("JSON values must not contain themselves")
            active.add(id(child))
            container: dict[str, JsonValue] | list[JsonValue] = {} if isinstance(child, Mapping) else []
            stack.append((child, _thaw_children(child), container))
            thawed: JsonValue = container
        else:
            thawed = cast("JsonValue", child)
        if isinstance(output, dict):
            assert key is not None
            output[key] = thawed
        else:
            output.append(thawed)
    return root


def _thaw_children(value: object) -> Iterator[tuple[str | None, object]]:
    """Iterate a frozen container's children as ``(key, child)`` pairs, with ``None`` keys for arrays."""
    if isinstance(value, Mapping):
        return iter(value.items())
    assert isinstance(value, tuple)
    return ((None, child) for child in value)


__all__ = [
    "FrozenJsonValue",
    "JsonScalar",
    "JsonValue",
    "freeze_json",
    "thaw_json",
]
