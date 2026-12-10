"""Tests for the protocol-neutral JSON freeze/thaw model."""

from types import MappingProxyType

import pytest

import httk.serve.dsp.models as dsp_models
from httk.serve import jsondata
from httk.serve.jsondata import freeze_json, thaw_json


def test_freeze_json_returns_immutable_containers_independent_of_input() -> None:
    """Freezing copies nested containers so later input mutation is not observed."""
    source: dict[str, object] = {"outer": {"inner": [1, 2]}, "list": [{"k": "v"}]}
    frozen = freeze_json(source)
    assert isinstance(frozen, MappingProxyType)
    outer = frozen["outer"]
    assert isinstance(outer, MappingProxyType)
    assert isinstance(outer["inner"], tuple)
    entries = frozen["list"]
    assert isinstance(entries, tuple)
    assert isinstance(entries[0], MappingProxyType)

    inner = source["outer"]
    assert isinstance(inner, dict)
    inner["inner"].append(3)
    source["list"].append({"k": "w"})  # type: ignore[attr-defined]
    assert outer["inner"] == (1, 2)
    assert len(entries) == 1


def test_freeze_json_rejects_non_finite_floats() -> None:
    """Non-finite floats are rejected with ValueError."""
    for value in (float("inf"), float("-inf"), float("nan")):
        with pytest.raises(ValueError, match="JSON floats must be finite"):
            freeze_json(value)


def test_freeze_json_rejects_non_string_keys() -> None:
    """Object keys that are not strings are rejected with TypeError."""
    with pytest.raises(TypeError, match="JSON object keys must be strings"):
        freeze_json({1: "one"})


def test_freeze_json_rejects_non_json_types() -> None:
    """Arbitrary non-JSON values are rejected with a descriptive TypeError."""
    with pytest.raises(TypeError, match=r"Expected a JSON-compatible value, got set"):
        freeze_json({1, 2, 3})
    with pytest.raises(TypeError, match=r"Expected a JSON-compatible value, got object"):
        freeze_json(object())


def test_freeze_json_accepts_lists_and_tuples_and_produces_tuples() -> None:
    """Both list and tuple inputs freeze into tuples."""
    assert freeze_json([1, 2, 3]) == (1, 2, 3)
    assert freeze_json((1, 2, 3)) == (1, 2, 3)
    assert isinstance(freeze_json([1]), tuple)
    assert isinstance(freeze_json((1,)), tuple)


def test_thaw_json_returns_independent_plain_containers() -> None:
    """Thawing yields plain dict/list values independent of the frozen input."""
    frozen = freeze_json({"a": [1, {"b": 2}]})
    assert isinstance(frozen, MappingProxyType)
    frozen_a = frozen["a"]
    assert isinstance(frozen_a, tuple)
    thawed = thaw_json(frozen)
    assert thawed == {"a": [1, {"b": 2}]}
    assert isinstance(thawed, dict)
    entries = thawed["a"]
    assert isinstance(entries, list)
    assert isinstance(entries[1], dict)
    entries.append(99)
    assert len(frozen_a) == 2


def test_scalars_pass_through_unchanged() -> None:
    """Scalar values round-trip identically, including booleans, None, and zero."""
    for value in ("text", 0, 42, -1.5, True, False, None):
        assert freeze_json(value) == value
        assert thaw_json(value) == value


def test_dsp_models_reexports_the_same_freeze_json() -> None:
    """The DSP models re-export is the object defined in httk.serve.jsondata."""
    assert dsp_models.freeze_json is jsondata.freeze_json
    assert dsp_models.thaw_json is jsondata.thaw_json


def test_freeze_and_thaw_do_not_recurse_on_deep_values() -> None:
    """Depth 100 000 neither exhausts the stack nor changes the value."""
    depth = 100_000
    source: list[object] = []
    current = source
    for _level in range(depth):
        child: list[object] = []
        current.append({"k": child, "n": 1.5})
        current = child
    frozen = freeze_json(source)
    thawed = thaw_json(frozen)
    for _level in range(depth):
        assert isinstance(frozen, tuple) and isinstance(thawed, list)
        frozen_entry, thawed_entry = frozen[0], thawed[0]
        assert isinstance(frozen_entry, MappingProxyType) and isinstance(thawed_entry, dict)
        assert frozen_entry["n"] == thawed_entry["n"] == 1.5
        frozen, thawed = frozen_entry["k"], thawed_entry["k"]
    assert frozen == () and thawed == []


def test_freeze_preserves_order_types_and_first_error() -> None:
    """Iterative freezing keeps key order, converts every level, and reports errors depth-first."""
    frozen = freeze_json({"b": [1, (2, {"z": None, "a": True})], "a": "x"})
    assert isinstance(frozen, MappingProxyType)
    assert list(frozen) == ["b", "a"]
    assert frozen == {"b": (1, (2, {"z": None, "a": True})), "a": "x"}
    with pytest.raises(TypeError, match="keys must be strings"):
        freeze_json({"a": [{"ok": 1}, {2: "bad"}], "b": {3}})
    with pytest.raises(ValueError, match="must be finite"):
        freeze_json([[1.0], [float("nan")], object()])
    assert thaw_json([1, (2,)]) == [1, (2,)]  # type: ignore[arg-type]  # a list is a scalar to thaw


def test_freeze_and_thaw_reject_self_containing_values() -> None:
    """A container that contains itself is refused instead of looping."""
    looped: list[object] = []
    looped.append([looped])
    with pytest.raises(ValueError, match="contain themselves"):
        freeze_json(looped)
    mapping: dict[str, object] = {}
    proxy = MappingProxyType(mapping)
    mapping["self"] = proxy
    with pytest.raises(ValueError, match="contain themselves"):
        thaw_json(proxy)  # type: ignore[arg-type]
    shared = [1]
    assert freeze_json([shared, shared]) == ((1,), (1,))
