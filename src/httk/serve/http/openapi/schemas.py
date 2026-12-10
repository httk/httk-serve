"""Offline JSON Schema registries for OpenAPI applications."""

from collections.abc import Iterable, Mapping
from copy import deepcopy
from types import MappingProxyType
from typing import Any

from jsonschema import FormatChecker, ValidationError
from jsonschema.validators import validator_for
from referencing import Registry, Resource
from referencing.exceptions import NoSuchResource
from referencing.jsonschema import DRAFT202012

_MISMATCH = "the request document does not match the contract"
"""Fixed reason for a schema mismatch whose keyword has no more specific reason."""

_VALIDATOR_REASONS: Mapping[str, str] = MappingProxyType(
    {
        "required": "a required member is missing",
        "dependentRequired": "a required member is missing",
        "type": "a member has the wrong type",
        "additionalProperties": "the document contains an unexpected member",
        "unevaluatedProperties": "the document contains an unexpected member",
        "enum": "a member has an unsupported value",
        "const": "a member has an unsupported value",
        "pattern": "a member has an invalid format",
        "format": "a member has an invalid format",
        "minLength": "a member is out of range",
        "maxLength": "a member is out of range",
        "minItems": "a member is out of range",
        "maxItems": "a member is out of range",
        "minProperties": "a member is out of range",
        "maxProperties": "a member is out of range",
        "minimum": "a member is out of range",
        "maximum": "a member is out of range",
        "exclusiveMinimum": "a member is out of range",
        "exclusiveMaximum": "a member is out of range",
    }
)
"""Closed mapping from a failed JSON Schema keyword to fixed server text.

The text never carries the instance, its location, property names, or the
validator's own message, all of which may hold client-supplied data.
"""


class OpenAPISchemaError(ValueError):
    """Report an unavailable or invalid JSON Schema document, or a document failing one.

    :param message: Server-side description of the failure.
    :param reason: For a document that does not satisfy its schema, fixed
        server text classifying the failed keyword, which never carries any
        part of the document; otherwise ``None``.
    :param diagnostic: The full validator diagnostic, which quotes the
        document, when the validation asked for it; otherwise ``None``.
    """

    def __init__(self, message: str, *, reason: str | None = None, diagnostic: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.diagnostic = diagnostic


def _validation_reason(error: ValidationError) -> str:
    """Classify a validation failure by its keyword into fixed server text."""
    keyword = error.validator
    return _VALIDATOR_REASONS.get(keyword, _MISMATCH) if isinstance(keyword, str) else _MISMATCH


class OpenAPISchemaRegistry:
    """Validate caller-supplied JSON Schema documents without network retrieval.

    The registry deep-copies supplied documents, so later caller mutations do
    not alter validation or offline reference resolution.

    :param documents: JSON Schema documents, each with a non-empty ``$id``.
    """

    def __init__(self, documents: Iterable[Mapping[str, Any]]) -> None:
        copied: dict[str, Mapping[str, Any]] = {}
        resources: list[tuple[str, Resource]] = []
        for source in documents:
            document = deepcopy(dict(source))
            identifier = document.get("$id")
            if not isinstance(identifier, str) or not identifier:
                raise OpenAPISchemaError("JSON Schemas must declare a non-empty $id")
            if identifier in copied:
                raise OpenAPISchemaError(f"duplicate JSON Schema $id: {identifier}")
            try:
                validator_for(document).check_schema(document)
                resource = Resource.from_contents(document, default_specification=DRAFT202012)
            except Exception as error:
                raise OpenAPISchemaError(f"invalid JSON Schema {identifier}: {error}") from error
            copied[identifier] = MappingProxyType(document)
            resources.append((identifier, resource))
        self._documents = MappingProxyType(copied)
        self._registry = Registry().with_resources(resources)

    def lookup(self, identifier: str) -> Mapping[str, Any]:
        """Return a schema document by its canonical identifier.

        :param identifier: Schema ``$id``.
        :return: Independent copy of the registered schema mapping.
        :raises OpenAPISchemaError: If no supplied schema has that identifier.
        """
        try:
            self._registry.contents(identifier)
        except NoSuchResource as error:
            raise OpenAPISchemaError(f"schema is not registered: {identifier}") from error
        return deepcopy(dict(self._documents[identifier]))

    def validate(self, identifier: str, value: Any, *, diagnostic: bool = False) -> None:
        """Validate a JSON-compatible value against an offline schema.

        By default a failure describes the document only by the class of the
        failed keyword, so the error is safe to derive a response from even
        when the document is untrusted. ``diagnostic=True`` adds the full
        validator diagnostic, with the failing value and its location, to the
        message and the error's ``diagnostic``; use it only for documents the
        server produced, such as responses.

        :param identifier: Schema ``$id``.
        :param value: JSON-compatible value to validate.
        :param diagnostic: Whether a failure carries the full validator diagnostic.
        :raises OpenAPISchemaError: If the schema is unavailable or validation
            fails; a failing document sets the error's ``reason``.
        """
        schema = dict(self.lookup(identifier))
        validator_class = validator_for(schema)
        reason: str | None = None
        try:
            validator_class.check_schema(schema)
            validator = validator_class(schema, registry=self._registry, format_checker=FormatChecker())
            validator.validate(value)
        except ValidationError as error:
            reason = _validation_reason(error)
            if diagnostic:
                detail = f"{error.message} at {error.json_path}"
                raise OpenAPISchemaError(
                    f"document does not satisfy {identifier}: {detail}", reason=reason, diagnostic=detail
                ) from None
        except Exception as error:
            if isinstance(error, OpenAPISchemaError):
                raise
            raise OpenAPISchemaError(f"invalid JSON Schema {identifier}: {error}") from error
        if reason is not None:
            # Raised outside the handler, so no chained exception keeps the validator's
            # message, instance or path, which may carry document data.
            raise OpenAPISchemaError(f"document does not satisfy {identifier}: {reason}", reason=reason)

    @property
    def identifiers(self) -> tuple[str, ...]:
        """Return supplied schema identifiers in caller order."""
        return tuple(self._documents)

    def __iter__(self):
        """Iterate over registered schema identifiers for lightweight inspection."""
        return iter(self._documents)


__all__ = ["OpenAPISchemaError", "OpenAPISchemaRegistry"]
