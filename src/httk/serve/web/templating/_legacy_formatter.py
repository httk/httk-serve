import ast
import re
import secrets
import string
from collections.abc import Mapping, Sequence
from html import escape
from typing import Any

from markupsafe import Markup


class UnquotedText(str):
    """Marker type for values that should bypass auto-escaping."""


_MAX_SPEC_NESTING = 2
"""Nesting depth of fields inside format specs, as :meth:`string.Formatter.vformat` allows."""


def _has_private_attribute(field_name: str) -> bool:
    """Report whether ``field_name`` traverses an underscore-prefixed attribute outside ``[...]``."""
    in_brackets = False
    for index, character in enumerate(field_name):
        if character == "[":
            in_brackets = True
        elif character == "]":
            in_brackets = False
        elif character == "." and not in_brackets and index + 1 < len(field_name) and field_name[index + 1] == "_":
            return True
    return False


# The standard format-spec mini-language with width and precision of at most three digits.
_BOUNDED_STANDARD_SPEC = re.compile(
    r"(?:.?[<>=^])?[-+ ]?z?#?0?[0-9]{0,3}[,_]?(?:\.[0-9]{1,3})?[bcdeEfFgGnosxX%]?\Z", re.DOTALL
)


class _Literals:
    """The values substituted into format specs during one render, held out of the template text.

    A formatted value in text that will be parsed again (a format spec, or an
    ``if``/``repeat`` body rendered inside one) is replaced by an opaque
    placeholder carrying a per-render random nonce, so no later parse can read
    a value as fields, ``::`` separators or ``::else::`` branches; the author's
    own text, including what an ``if`` or ``repeat`` renders from it, stays
    parseable. Placeholders are put back once, HTML-escaped in the finished
    rendered text, and unescaped as the literal key, argument or format spec of
    a ``getitem``, ``getattr``, ``call`` or standard format spec. A standard
    spec built from values must be a bounded standard format spec (width and
    precision of at most three digits), or the field renders empty.
    """

    def __init__(self) -> None:
        nonce = secrets.token_hex(8)
        self._open = f"\ue000{nonce}"
        self._pattern = re.compile(re.escape(self._open) + "([0-9]+)\ue001")
        self._values: list[tuple[str, str]] = []

    def hold(self, escaped: str, raw: str) -> str:
        """Return a placeholder for ``(escaped, raw)``, resolving nested placeholders first."""
        if not escaped and not raw:
            return ""
        self._values.append((self.resolve(escaped), self.resolve_raw(raw)))
        return f"{self._open}{len(self._values) - 1}\ue001"

    def resolve(self, text: str) -> str:
        """Put the HTML-escaped held values back in place of their placeholders."""
        return self._pattern.sub(lambda match: self._values[int(match.group(1))][0], text)

    def resolve_raw(self, text: str) -> str:
        """Put the unescaped held values back for lookup keys, call arguments and format specs."""
        return self._pattern.sub(lambda match: self._values[int(match.group(1))][1], text)


class HttkTemplateFormatter(string.Formatter):
    """Legacy *httk* web template formatter with HTML escaping and control format specs.

    Templates take keyword arguments only. Only the author's text is parsed:
    a value substituted into a nested format spec stays literal data through
    every later ``if``/``repeat`` pass (see :class:`_Literals`). The template
    context is passed explicitly through every call, so one instance renders
    concurrently and reentrantly.
    """

    def format_field(self, value: Any, format_spec: str) -> str:
        """Format one value under a legacy format spec, HTML-escaping it unless it is trusted.

        :param value: Value to format.
        :param format_spec: Legacy format spec.
        :return: The formatted text.
        """
        literals = _Literals()
        return literals.resolve(self._format_field(value, format_spec, None, {}, literals, nested=False))

    def _format_field(
        self,
        value: Any,
        spec: str,
        quote: bool | None,
        kwargs: Mapping[str, Any],
        literals: _Literals,
        *,
        nested: bool,
    ) -> str:
        """Format ``value`` under ``spec``; with ``nested``, the text will be parsed again, so values are held."""
        if spec == "unquoted" or spec.startswith("unquoted:"):
            return self._format_field(value, spec[len("unquoted:") :], False, kwargs, literals, nested=nested)
        if spec == "quote" or spec.startswith("quote:"):
            return self._format_field(value, spec[len("quote:") :], True, kwargs, literals, nested=nested)

        if spec.startswith("repeat:"):
            template = spec.partition("::")[-1]
            new_kwargs: dict[str, Any] = dict(kwargs)
            if "item" in new_kwargs:
                prior_items = new_kwargs.get("items")
                if isinstance(prior_items, list):
                    new_kwargs["items"] = [new_kwargs["item"]] + prior_items
                else:
                    new_kwargs["items"] = [new_kwargs["item"]]
            if "index" in new_kwargs:
                prior_indices = new_kwargs.get("indices")
                if isinstance(prior_indices, list):
                    new_kwargs["indices"] = [new_kwargs["index"]] + prior_indices
                else:
                    new_kwargs["indices"] = [new_kwargs["index"]]
            if "index1" in new_kwargs:
                prior_indices = new_kwargs.get("indices")
                if isinstance(prior_indices, list):
                    new_kwargs["indices"] = [new_kwargs["index1"]] + prior_indices
                else:
                    new_kwargs["indices"] = [new_kwargs["index1"]]

            def update_and_return(update: dict[str, Any]) -> dict[str, Any]:
                new_kwargs.update(update)
                return new_kwargs

            if value is None:
                raise ValueError(f"HttkTemplateFormatter: asked to loop over None for spec: {spec}")
            if isinstance(value, dict):
                return "".join(
                    [
                        self._render(
                            template,
                            update_and_return({"item": value[key], "index": key, "index1": key}),
                            literals,
                            nested,
                        )
                        for key in value
                    ]
                )
            if not isinstance(value, Sequence):
                return ""
            return "".join(
                [
                    self._render(
                        template, update_and_return({"item": value[i], "index": i, "index1": i + 1}), literals, nested
                    )
                    for i in range(len(value))
                ]
            )

        if spec == "call" or spec.startswith("call:"):
            callargs, _sep, newspec = spec.partition("::")
            callargs_list = callargs.split(":")
            parsed_callargs: list[Any] = []
            for arg in callargs_list:
                if arg.startswith("{") and arg.endswith("}"):
                    parsed_callargs.append(self.get_field(arg[1:-1], (), kwargs)[0])
                else:
                    parsed_callargs.append(literals.resolve_raw(arg))

            if hasattr(value, "__repr__") and ("of float object" in repr(value) or "of int object" in repr(value)):
                for callarg_idx in range(1, len(parsed_callargs)):
                    try:
                        if parsed_callargs[callarg_idx] == "nan":
                            parsed_callargs[callarg_idx] = float("nan")
                        else:
                            parsed_callargs[callarg_idx] = ast.literal_eval(str(parsed_callargs[callarg_idx]))
                    except (ValueError, SyntaxError):
                        pass

            if not callable(value):
                raise TypeError(f"Templateengine_httk: tried to call non-callable value: {value!r}")
            result = value(*parsed_callargs[1:])
            return self._format_field(result, newspec, quote, kwargs, literals, nested=nested)

        if spec.startswith(("getitem:", "getattr:")):
            x, _dummy, newspec = spec.partition(":")[2].partition("::")
            call_func: str | None = None
            if ":call" in x:
                call_func = x.partition(".")[-1].split(":")[0]
                x = x.partition(".")[0]
            idx: Any
            if x.startswith("{") and x.endswith("}"):
                idx = self.get_field(x[1:-1], (), kwargs)[0]
            else:
                idx = literals.resolve_raw(x)
            if spec.startswith("getattr:") and str(idx).startswith("_"):
                return ""
            try:
                val = value[idx] if spec.startswith("getitem:") else getattr(value, str(idx))
            except (TypeError, KeyError, AttributeError, IndexError):
                try:
                    int_idx = int(str(idx))
                    val = value[int_idx] if spec.startswith("getitem:") else ""
                except (TypeError, ValueError, KeyError, IndexError):
                    return ""

            if call_func is not None:
                if call_func.startswith("_"):
                    return ""
                try:
                    val = getattr(val, call_func)
                except AttributeError:
                    return ""
                newspec = "call" + spec.partition(":call")[-1]
            return self._format_field(val, newspec, quote, kwargs, literals, nested=nested)

        if spec.startswith(("if:", "if-not:", "if-set:", "if-unset:")):
            outcome = (
                (spec.startswith("if:") and bool(value))
                or (spec.startswith("if-not:") and not bool(value))
                or (spec.startswith("if-set:") and value is not None)
                or (spec.startswith("if-unset:") and value is None)
            )

            if "::else::" in spec:
                if not outcome:
                    template = spec.partition("::else::")[-1]
                else:
                    template = spec.partition("::else::")[0].partition("::")[-1]
            else:
                if not outcome:
                    return ""
                template = spec.partition("::")[-1]
            return self._render(template, kwargs, literals, nested)

        if value is None:
            return ""

        standard_spec = literals.resolve_raw(spec)
        if standard_spec != spec:
            # A spec built from values is only a bounded standard format spec, so a
            # value cannot choose a huge width or reach a custom ``__format__``; one
            # the value's type rejects renders empty rather than failing the page.
            if _BOUNDED_STANDARD_SPEC.fullmatch(standard_spec) is None:
                return ""
            try:
                raw_output = super().format_field(value, standard_spec)
            except ValueError:
                return ""
        else:
            raw_output = super().format_field(value, standard_spec)
        if quote is None:
            quote = not isinstance(value, (UnquotedText, Markup))
        escaped_output = escape(raw_output, quote=True).replace("'", "&apos;") if quote else raw_output
        return literals.hold(escaped_output, raw_output) if nested else escaped_output

    def get_field(
        self,
        field_name: str,
        args: Sequence[Any],
        kwargs: Mapping[str, Any],
    ) -> tuple[Any, Any]:
        if _has_private_attribute(field_name):
            return None, field_name
        try:
            return super().get_field(field_name, args, kwargs)
        except (KeyError, AttributeError):
            return None, field_name

    def vformat(  # pyright: ignore[reportIncompatibleMethodOverride]
        self, format_string: str, args: Sequence[Any], kwargs: Mapping[str, Any]
    ) -> str:
        """Render a legacy template.

        :param format_string: Template text.
        :param args: Positional arguments; legacy templates take none.
        :param kwargs: Template context.
        :return: The rendered text.
        :raises TypeError: If positional arguments are given.
        :raises ValueError: If fields nest deeper than format specs allow.
        """
        if args:
            raise TypeError("legacy templates take keyword arguments only")
        literals = _Literals()
        return literals.resolve(self._render(format_string, kwargs, literals, False))

    def _render(self, template: str, kwargs: Mapping[str, Any], literals: _Literals, nested: bool) -> str:
        """Render a template or ``if``/``repeat`` body, leaving placeholders for the caller to resolve."""
        return self._expand(template, kwargs, _MAX_SPEC_NESTING, literals, nested=nested)

    def _expand(
        self, format_string: str, kwargs: Mapping[str, Any], depth: int, literals: _Literals, *, nested: bool
    ) -> str:
        """Substitute the fields of ``format_string``; ``nested`` text is parsed again, so its values are held.

        A spec is always parsed again by its field's directive, so its own fields expand as ``nested``.
        """
        if depth < 0:
            raise ValueError("Max string recursion exceeded")
        parts: list[str] = []
        for literal, field_name, spec, conversion in self.parse(format_string):
            parts.append(literal)
            if field_name is None:
                continue
            value = self.convert_field(self.get_field(field_name, (), kwargs)[0], conversion)
            expanded_spec = self._expand(spec or "", kwargs, depth - 1, literals, nested=True)
            parts.append(self._format_field(value, expanded_spec, None, kwargs, literals, nested=nested))
        return "".join(parts)
