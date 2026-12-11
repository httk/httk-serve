"""Validate OPTIMADE paths, versions, and query parameters."""

import re
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlparse

from ..model.errors import OptimadeError
from ..model.request import (
    RawRequest,
    RequestedSlice,
    ValidatedParameters,
    ValidatedRequest,
    representation_below_base,
)
from ..model.versions import optimade_default_url_version, optimade_default_version, optimade_supported_versions
from ..schema.served import ServedSchema, derived_endpoint_name

# The filter lexer is quadratic in input length (16 KB ~ 6 s of CPU) and runs
# synchronously on the ASGI event loop, so one oversized filter would block all
# clients. Raising this bound therefore REQUIRES a lexer performance fix first.
FILTER_LENGTH_MAX = 4096

# A single dimension_slices specification: a dimension name, then '[', the
# start/stop/step components (optional non-negative ASCII decimal integers of
# at most 19 digits) separated by two mandatory colons, then ']'.
_DIMENSION_SLICE_RE = re.compile(r'([^\[\]:]+)\[([0-9]{0,19}):([0-9]{0,19}):([0-9]{0,19})\]')
_CANONICAL_POSITIVE_INTEGER_RE = re.compile(r'[1-9][0-9]*')
# Integer query parameters: ASCII decimal digits only, at most 19 of them, so
# int() never sees a long, signed, underscored, padded or non-ASCII numeral.
_NONNEGATIVE_INTEGER_PARAMETER_RE = re.compile(r'[0-9]{1,19}')
# page_offset keeps accepting a negative value, which is treated as 0.
_INTEGER_PARAMETER_RE = re.compile(r'-?[0-9]{1,19}')
# Values stored or compared as SQLite INTEGER must stay below 2**63.
_INTEGER_PARAMETER_LIMIT = 2**63
# An alternative-kind token: a lowercase letter then lowercase alphanumerics/underscores.
_ALTERNATIVE_KIND_RE = re.compile(r'[a-z][a-z0-9_]*')
# An api_hint value, vMAJOR[.MINOR[.PATCH]] with at most 4 digits per component (matched with fullmatch).
_API_HINT_RE = re.compile(r'v([0-9]{1,4})(?:\.[0-9]{1,4}){0,2}')
# A property name in response_fields or sort: an OPTIMADE filter identifier
# (a lowercase letter or underscore, then lowercase letters, digits and
# underscores), optionally followed by dotted member segments.
_PROPERTY_NAME_RE = re.compile(r'[a-z_][a-z0-9_]*(?:\.[a-z0-9_]+)*')
# A sort item: a property name, optionally preceded by '-' for descending order.
_SORT_TOKEN_RE = re.compile(r'-?' + _PROPERTY_NAME_RE.pattern)
# Bounds on the comma-separated name lists of response_fields, sort and include.
_NAME_LENGTH_MAX = 128
_NAME_COUNT_MAX = 256


def _bad_parameter(parameter: str, detail: str) -> OptimadeError:
    """Return a ``400`` naming ``parameter`` (a server-side name) with fixed ``detail``."""
    return OptimadeError(detail, 400, "Bad request", source={"parameter": parameter})


def _name_tokens(
    value: str, parameter: str, grammar: re.Pattern[str], kind: str, served: tuple[str, ...] = ()
) -> list[str]:
    """Split a comma-separated name list and check every name against ``grammar``.

    Surrounding whitespace is stripped and empty items are skipped. The
    refusal names only the parameter, never a value.

    :param value: Raw parameter value.
    :param parameter: Parameter name, for the error.
    :param grammar: Pattern every name must fully match.
    :param kind: Plural noun describing the names, for the error.
    :param served: Server-side names admitted even outside ``grammar``.
    :return: The non-empty names in order.
    :raises httk.serve.optimade.model.errors.OptimadeError: 400 if a name breaks the grammar or the bounds.
    """
    parts = value.split(",", _NAME_COUNT_MAX)
    tokens = [part.strip() for part in parts]
    if len(parts) > _NAME_COUNT_MAX or any(
        len(token) > _NAME_LENGTH_MAX or (token and grammar.fullmatch(token) is None and token not in served)
        for token in tokens
    ):
        raise _bad_parameter(
            parameter, f"The {parameter} parameter of this request is not a comma-separated list of {kind}."
        )
    return [token for token in tokens if token]


def _sort_tokens(value: str) -> list[tuple[str, bool]]:
    """Split the ``sort`` parameter into grammar-checked ``(name, descending)`` pairs.

    :param value: Raw ``sort`` value.
    :return: The property names in order, each with whether it sorts descending.
    :raises httk.serve.optimade.model.errors.OptimadeError: 400 if a name breaks the grammar or the bounds.
    """
    tokens = _name_tokens(value, "sort", _SORT_TOKEN_RE, "property names, each optionally preceded by '-'")
    return [(token[1:], True) if token.startswith("-") else (token, False) for token in tokens]


def _integer_parameter(query: dict[str, str], parameter: str, pattern: re.Pattern[str], detail: str) -> int:
    """Return an integer query parameter matched by ``pattern`` and below ``2**63`` in magnitude.

    :param query: Parsed query parameters.
    :param parameter: Name of the parameter to read.
    :param pattern: Pattern the whole value must match before ``int()`` sees it.
    :param detail: Fixed refusal text naming the parameter.
    :return: The parameter's value.
    :raises httk.serve.optimade.model.errors.OptimadeError: 400 with the fixed ``detail``.
    """
    value = query[parameter]
    if pattern.fullmatch(value) is None:
        raise _bad_parameter(parameter, detail)
    number = int(value)
    if abs(number) >= _INTEGER_PARAMETER_LIMIT:
        raise _bad_parameter(parameter, detail)
    return number


def _framed_name(sentence: str, name: str) -> str:
    """Return ``sentence`` naming a grammar-checked request ``name``, single-quoted at its end."""
    return f"{sentence}: '{name}'."


@dataclass(slots=True)
class _ResponseFields:
    """Grammar-checked ``response_fields`` names classified against the served schema."""

    accepted: list[str] = field(default_factory=list)
    """Every attribute name kept, in request order; served ones in their canonical spelling."""
    recognized: list[str] = field(default_factory=list)
    """Served names, canonical."""
    unrecognized: list[str] = field(default_factory=list)
    """Defined-but-unserved names and unknown foreign-prefixed names, served as null."""
    foreign: bool = False
    """Whether an unknown foreign-prefixed name was requested."""
    property_metadata: bool = False
    """Whether the reserved ``property_metadata`` token was requested."""


def _classify_response_fields(endpoint: str, tokens: list[str], schema: ServedSchema) -> _ResponseFields:
    """Classify grammar-checked ``response_fields`` names for an entry endpoint.

    :param endpoint: Entry endpoint the names are requested from.
    :param tokens: Grammar-checked names in request order.
    :param schema: Served schema.
    :return: The classified names.
    :raises httk.serve.optimade.model.errors.OptimadeError: 400 framing an unknown
        unprefixed or recognized-prefix name.
    """
    fields = _ResponseFields()
    valid_fields = schema.properties_by_entry[endpoint]
    for response_field in tokens:
        if response_field == 'property_metadata':
            # A reserved token requesting per-property metadata rather than an
            # attribute; it must not be treated as an attribute, nor rejected.
            fields.property_metadata = True
            continue
        if response_field in valid_fields:
            # Defensive programming; don't trust '=='/in to be byte-for-byte equivalent,
            # so don't use the insecure string from the user
            canonical = valid_fields[valid_fields.index(response_field)]
            fields.recognized.append(canonical)
            fields.accepted.append(canonical)
            continue
        if response_field in schema.unknown_response_fields[endpoint]:
            pass
        elif response_field.startswith(schema.recognized_prefixes) or response_field[0] != '_':
            raise _bad_parameter(
                "response_fields",
                _framed_name(
                    "The response_fields parameter of this request names a property this service does not serve",
                    response_field,
                ),
            )
        else:
            fields.foreign = True
        fields.unrecognized.append(response_field)
        fields.accepted.append(response_field)
    return fields


def _is_printable_ascii(value: str) -> bool:
    """Return whether ``value`` is a non-empty printable ASCII identifier."""
    return len(value) > 0 and all(ord(char) >= 32 and ord(char) <= 126 for char in value)


def _is_url_version_segment(segment: str) -> bool:
    """Return whether a path segment has the form of a versioned base URL segment (``v1``, ``v1.3``...)."""
    return len(segment) >= 2 and segment[0] == 'v' and segment[1] in "0123456789"


def _versioned_baseurl(baseurl: str, url_version: str | None) -> str:
    """Return the URL base from which links for this request are generated."""
    if url_version is None:
        return baseurl
    return baseurl.rstrip("/") + "/" + url_version + "/"


def _parse_dimension_slices(value: str) -> dict[str, RequestedSlice]:
    """Parse the ``dimension_slices`` query parameter into requested slices.

    :param value: Raw ``dimension_slices`` value.
    :return: Requested slices keyed by dimension name.
    :raises httk.serve.optimade.model.errors.OptimadeError: 400 with fixed text for a malformed
        specification, an excessive slice count or name length, a bound of ``2**63`` or more,
        or a zero step.
    """
    parts = value.split(",", _NAME_COUNT_MAX)
    if len(parts) > _NAME_COUNT_MAX:
        raise _bad_parameter(
            "dimension_slices",
            "The dimension_slices parameter of this request is not a comma-separated list of "
            "name[start:stop:step] slices with decimal integer bounds below 2^63.",
        )
    result: dict[str, RequestedSlice] = {}
    for raw_part in parts:
        part = raw_part.strip()
        if part == "":
            continue
        match = _DIMENSION_SLICE_RE.fullmatch(part)
        bounds = [int(text) if text != "" else None for text in match.groups()[1:]] if match is not None else []
        if (
            match is None
            or len(match.group(1)) > _NAME_LENGTH_MAX
            or any(bound is not None and bound >= _INTEGER_PARAMETER_LIMIT for bound in bounds)
        ):
            raise _bad_parameter(
                "dimension_slices",
                "The dimension_slices parameter of this request is not a comma-separated list of "
                "name[start:stop:step] slices with decimal integer bounds below 2^63.",
            )
        start, stop, step = bounds
        if step == 0:
            raise _bad_parameter("dimension_slices", "dimension_slices step must be a non-zero positive integer.")
        result[match.group(1)] = RequestedSlice(start=start, stop=stop, step=step)
    return result


def _validate_query(
    endpoint: str, query: dict[str, str], schema: ServedSchema, page_limit_max: int
) -> ValidatedParameters:
    validated_parameters = ValidatedParameters()

    if ('response_format' in query and query['response_format'] is not None) and query['response_format'] != 'json':
        raise OptimadeError("Requested response_format not supported.", 400, "Bad request")

    if 'page_limit' in query and query['page_limit'] is not None:
        # A negative limit must not reach the backend: the execution layer
        # interprets negative limits as "no bound", which would bypass the cap.
        validated_parameters.page_limit = _integer_parameter(
            query,
            'page_limit',
            _NONNEGATIVE_INTEGER_PARAMETER_RE,
            "The page_limit parameter of this request is not a non-negative decimal integer.",
        )
        if validated_parameters.page_limit > page_limit_max:
            # OPTIMADE: the service MAY cap page_limit and MUST answer a larger
            # request with 403 Forbidden rather than silently clamping.
            raise OptimadeError(
                f"page_limit larger than the maximum supported ({page_limit_max}).",
                403,
                "Forbidden",
                source={"parameter": "page_limit"},
            )

    if 'page_offset' in query and query['page_offset'] is not None:
        # A negative offset is accepted and treated as 0.
        validated_parameters.page_offset = max(
            _integer_parameter(
                query,
                'page_offset',
                _INTEGER_PARAMETER_RE,
                "The page_offset parameter of this request is not a decimal integer below 2^63.",
            ),
            0,
        )

    if 'response_fields' in query and query['response_fields'] is not None:
        if endpoint in schema.properties_by_entry:
            tokens = _name_tokens(query['response_fields'], 'response_fields', _PROPERTY_NAME_RE, "property names")
            fields = _classify_response_fields(endpoint, tokens, schema)
            validated_parameters.response_fields = ",".join(fields.accepted)
        else:
            validated_parameters.response_fields = ""

    # Validating the filter string is deferred to its parser. An empty or
    # whitespace-only filter is no filter (as in optimade-python-tools).
    if 'filter' in query and query['filter'] is not None and query['filter'].strip():
        if len(query['filter']) > FILTER_LENGTH_MAX:
            raise OptimadeError(
                "The filter exceeds the maximum supported length (4096 characters).", 400, "Bad request"
            )
        validated_parameters.filter = query['filter']

    # The sort parameter is only meaningful for entry endpoints; on other
    # endpoints it is ignored. The raw string is stored here; parsing into
    # (property, descending) pairs happens in validate_optimade_request.
    if (
        'sort' in query
        and query['sort'] is not None
        and endpoint in schema.all_entries + schema.revision_endpoints + schema.alt_endpoints
    ):
        validated_parameters.sort = query['sort']

    # The include parameter is only meaningful for entry and alternative
    # endpoints. The raw string is stored here only when the client explicitly
    # provides it (so next-links reproduce the user's intent); parsing into the
    # list of served entry types happens in validate_optimade_request.
    if 'include' in query and query['include'] is not None and endpoint in schema.all_entries + schema.alt_endpoints:
        validated_parameters.include = query['include']

    if '_httk_as_of' in query and query['_httk_as_of'] is not None:
        value = query['_httk_as_of']
        detail = "The _httk_as_of parameter of this request is not a canonical non-negative decimal integer below 2^63."
        if len(value) > 1 and value.startswith('0'):
            raise _bad_parameter('_httk_as_of', detail)
        validated_parameters.as_of = _integer_parameter(query, '_httk_as_of', _NONNEGATIVE_INTEGER_PARAMETER_RE, detail)

    return validated_parameters


def validate_optimade_request(
    request: RawRequest, version: str, schema: ServedSchema, page_limit_max: int = 50
) -> ValidatedRequest:
    """Validate a raw request against an explicit served schema.

    :param request: Raw request supplied by the web layer.
    :param version: API version selected for the request.
    :param schema: Served entry and property schema.
    :param page_limit_max: Largest accepted ``page_limit``; larger requests raise 403.
    :return: Canonical request and validated query parameters.
    :raises httk.serve.optimade.model.errors.OptimadeError: If the path, version, or query is invalid.
    """
    endpoint = request.endpoint
    request_id = request.request_id
    revisions = False
    alternatives = False
    request_immutable_id: str | None = None
    endpoint_path: str | None = None
    validated_version = request.version if request.version is not None else optimade_default_version
    url_version: str | None = None
    partial_data_parts: tuple[str, str, str] | None = None

    if request.relurl is not None:
        relurl = request.relurl
    else:
        relurl = request.representation.partition('?')[0]

    endpoint_str = relurl.strip("/")

    potential_optimade_version, _sep, rest = endpoint_str.partition('/')

    if _is_url_version_segment(potential_optimade_version):
        if potential_optimade_version in optimade_supported_versions:
            validated_version = optimade_supported_versions[potential_optimade_version]
            url_version = potential_optimade_version
            endpoint_str = rest
        else:
            raise OptimadeError(
                "Unsupported version requested. Supported versioned base URLs are: "
                + (", ".join(["/" + str(x) for x in optimade_supported_versions])),
                553,
                "Bad request",
            )

    if endpoint is None:
        parts = endpoint_str.split('/')
        first_level_endpoint = parts[0]

        # First check fixed endpoints
        if endpoint_str in schema.valid_endpoints:
            # Defensive programming; don't trust '=='/in to be byte-for-byte equivalent,
            # so don't use the insecure string from the user
            endpoint = schema.valid_endpoints[schema.valid_endpoints.index(endpoint_str)]

        # Then check "entries" endpoint with a request_id
        elif first_level_endpoint in schema.revision_endpoints:
            if len(parts) == 2 and _is_printable_ascii(parts[1]):
                endpoint = schema.revision_endpoints[schema.revision_endpoints.index(first_level_endpoint)]
                revisions = True
                request_immutable_id = parts[1]
            else:
                raise OptimadeError("Request for non-existing endpoint.", 404, "Not Found")

        # Then the global alternatives collection's composite single.
        elif first_level_endpoint in schema.alt_endpoints:
            if len(parts) == 2 and _is_printable_ascii(parts[1]):
                endpoint = schema.alt_endpoints[schema.alt_endpoints.index(first_level_endpoint)]
                alternatives = True
                request_immutable_id = parts[1]
            else:
                raise OptimadeError("Request for non-existing endpoint.", 404, "Not Found")

        # Then check base entry and stored-revision paths.
        elif first_level_endpoint in schema.all_entries:
            # Defensive programming; don't trust '=='/in to be byte-for-byte equivalent,
            # so don't use the insecure string from the user
            endpoint = schema.valid_endpoints[schema.valid_endpoints.index(first_level_endpoint)]
            if len(parts) == 1:
                request_id = None
            elif len(parts) == 2 and _is_printable_ascii(parts[1]):
                request_id = parts[1]
            elif (
                endpoint in schema.revision_base.values()
                and len(parts) in (3, 4)
                and parts[2] == "_httk_revs"
                and _is_printable_ascii(parts[1])
                and (len(parts) == 3 or parts[3] == "" or _is_printable_ascii(parts[3]))
            ):
                revision_endpoint = derived_endpoint_name(endpoint, "revs")
                endpoint = revision_endpoint
                revisions = True
                request_id = parts[1]
                endpoint_path = "/".join(parts[:3])
                if len(parts) == 4 and parts[3] != "":
                    if _CANONICAL_POSITIVE_INTEGER_RE.fullmatch(parts[3]) is None:
                        raise OptimadeError("Request for non-existing endpoint.", 404, "Not Found")
                    request_immutable_id = request_id + "~" + parts[3]
            elif (
                endpoint in schema.alt_base.values()
                and len(parts) in (3, 4)
                and parts[2] == "_httk_alts"
                and _is_printable_ascii(parts[1])
                and (len(parts) == 3 or parts[3] == "" or _is_printable_ascii(parts[3]))
            ):
                alt_endpoint = derived_endpoint_name(endpoint, "alts")
                endpoint = alt_endpoint
                alternatives = True
                request_id = parts[1]
                endpoint_path = "/".join(parts[:3])
                if len(parts) == 4 and parts[3] != "":
                    if _ALTERNATIVE_KIND_RE.fullmatch(parts[3]) is None:
                        raise OptimadeError("Request for non-existing endpoint.", 404, "Not Found")
                    request_immutable_id = request_id + "~" + parts[3]
            elif len(parts) > 1 and not _is_printable_ascii(parts[1]):
                raise OptimadeError("Unexpected characters in entry id.", 400, "Bad request")
            else:
                raise OptimadeError("Request for non-existing endpoint.", 404, "Not Found")

        # Then check the partial data endpoint: partial_data/<entry>/<id>/<property>
        elif first_level_endpoint == 'partial_data':
            parts = endpoint_str.split('/')
            if len(parts) != 4:
                raise OptimadeError("Request for non-existing endpoint.", 404, "Not Found")
            _partial, pd_entry, pd_id, pd_property = parts
            if pd_entry not in schema.all_entries + schema.revision_endpoints:
                raise OptimadeError("Request for non-existing endpoint.", 404, "Not Found")
            # Defensive programming; don't trust '=='/in to be byte-for-byte
            # equivalent, so don't use the insecure string from the user.
            valid_entries = schema.all_entries + schema.revision_endpoints
            pd_entry = valid_entries[valid_entries.index(pd_entry)]
            if len(pd_id) == 0 or not all(ord(c) >= 32 and ord(c) <= 126 for c in pd_id):
                raise OptimadeError("Unexpected characters in entry id.", 400, "Bad request")
            if pd_property not in schema.properties_by_entry[pd_entry]:
                raise OptimadeError("Request for non-existing endpoint.", 404, "Not Found")
            valid_properties = schema.properties_by_entry[pd_entry]
            pd_property = valid_properties[valid_properties.index(pd_property)]
            endpoint = 'partial_data'
            request_id = None
            partial_data_parts = (pd_entry, pd_id, pd_property)

        # Finally check the special versions endpoint
        elif endpoint_str == 'versions':
            if url_version is not None:
                raise OptimadeError(
                    "Request for non-existing endpoint. "
                    "The 'versions' endpoint is only available on the unversioned URL.",
                    404,
                    "Not Found",
                )
            endpoint = 'versions'
            request_id = None

        if endpoint is None:
            raise OptimadeError("Request for non-existing endpoint.", 404, "Bad request")

    if endpoint in schema.revision_endpoints:
        revisions = True
    if endpoint in schema.alt_endpoints:
        alternatives = True

    if request.query is not None:
        query = request.query
    else:
        if request.querystr is not None:
            querystr = request.querystr
        else:
            querystr = urlparse(request.representation).query
        query = dict(parse_qsl(querystr, keep_blank_values=True))

    validated_request = ValidatedRequest(
        baseurl=_versioned_baseurl(request.baseurl, url_version),
        representation=representation_below_base(request.representation),
        endpoint=endpoint,
        version=validated_version,
        url_version=url_version,
        request_id=request_id,
        revisions=revisions,
        alternatives=alternatives,
        request_immutable_id=request_immutable_id,
        endpoint_path=endpoint_path,
        query=_validate_query(endpoint, query, schema, page_limit_max),
    )

    if 'response_fields' in query and query['response_fields'] is not None:
        if endpoint in schema.properties_by_entry:
            tokens = _name_tokens(query['response_fields'], 'response_fields', _PROPERTY_NAME_RE, "property names")
            fields = _classify_response_fields(endpoint, tokens, schema)
            validated_request.property_metadata_requested = fields.property_metadata
            validated_request.recognized_response_fields += fields.recognized
            validated_request.unrecognized_response_fields += fields.unrecognized
            if fields.foreign:
                # One fixed warning however many names: the names come from the request.
                validated_request.warnings.append(
                    {
                        "type": "warning",
                        "title": "Unrecognized response field",
                        "detail": (
                            "One or more provider-specific response fields requested are unknown to this "
                            "service and are served as null."
                        ),
                    }
                )
    else:
        if endpoint in schema.default_response_fields:
            validated_request.recognized_response_fields = list(schema.default_response_fields[endpoint])

    if endpoint in schema.required_response_fields:
        for response_field in schema.required_response_fields[endpoint]:
            if response_field not in validated_request.recognized_response_fields:
                validated_request.recognized_response_fields += [response_field]

    # Parse the sort parameter (JSON:API 1.1: comma-separated property names,
    # a leading '-' meaning descending) into (property, descending) pairs.
    if validated_request.query.sort is not None:
        sortable = schema.sortable_response_fields[endpoint]
        for name, descending in _sort_tokens(validated_request.query.sort):
            if name not in sortable:
                raise _bad_parameter(
                    'sort',
                    _framed_name("The sort parameter of this request names a property that cannot be sorted on", name),
                )
            # Defensive programming; don't trust '=='/in to be byte-for-byte
            # equivalent, so don't use the insecure string from the user.
            canonical = sortable[sortable.index(name)]
            if any(canonical == sorted_name for sorted_name, _descending in validated_request.sort_fields):
                raise _bad_parameter(
                    'sort', "The sort parameter of this request names the same property more than once."
                )
            validated_request.sort_fields.append((canonical, descending))

    # Parse the include parameter (a comma-separated list of relationship
    # paths) into the list of served entry types whose related resources are to
    # be returned under the top-level "included" field. When the parameter is
    # absent, the default is the endpoint's configured default_includes, always
    # unioned with 'references' (filtered to the served entry types); an
    # explicit empty string means include nothing; each listed path must be a
    # served entry type (only depth-1 paths are supported) or the request is
    # rejected with 400. Alternative endpoints honour an explicit include and
    # have no default includes.
    if endpoint in schema.all_entries + schema.alt_endpoints:
        if validated_request.query.include is None:
            validated_request.include_paths = list(schema.default_include_paths.get(endpoint, ()))
        elif validated_request.query.include.strip() == "":
            validated_request.include_paths = []
        else:
            for token in _name_tokens(
                validated_request.query.include,
                'include',
                _PROPERTY_NAME_RE,
                "relationship names",
                # A served entry type outside the identifier grammar (such as a
                # hyphenated custom type) stays includable; any other such token
                # is refused without being named.
                served=schema.all_entries,
            ):
                if token not in schema.all_entries:
                    raise _bad_parameter(
                        'include',
                        _framed_name(
                            "The include parameter of this request names a relationship that is not served", token
                        ),
                    )
                # Defensive programming; don't trust '=='/in to be byte-for-byte
                # equivalent, so don't use the insecure string from the user.
                canonical = schema.all_entries[schema.all_entries.index(token)]
                validated_request.include_paths.append(canonical)

    # The partial data endpoint carries the target entry/id/property in the URL
    # path and an optional non-negative ``offset`` query parameter.
    if endpoint == 'partial_data':
        validated_request.partial_data_parts = partial_data_parts
        if 'offset' in query and query['offset'] is not None and query['offset'] != "":
            validated_request.partial_data_offset = _integer_parameter(
                query,
                'offset',
                _NONNEGATIVE_INTEGER_PARAMETER_RE,
                "The offset parameter of this request is not a non-negative decimal integer below 2^63.",
            )

    # The dimension_slices parameter is only supported on single-entry endpoints.
    if (
        'dimension_slices' in query
        and query['dimension_slices'] is not None
        and query['dimension_slices'].strip() != ""
        and endpoint in schema.all_entries + schema.revision_endpoints + schema.alt_endpoints
    ):
        if validated_request.request_id is None:
            raise _bad_parameter('dimension_slices', "dimension_slices is only supported on single-entry endpoints.")
        validated_request.query.dimension_slices = _parse_dimension_slices(query['dimension_slices'])

    if validated_request.version != version:
        raise OptimadeError("validate_optimade_request: unexpected version", 500, "Internal server error")

    return validated_request


def redirect_url_version(request: RawRequest) -> str | None:
    """Return the versioned base URL segment an unversioned API request redirects to.

    The base URL landing page, ``/versions`` and requests that already name a
    version segment are served directly. Other requests are API requests under
    the unversioned base URL: they redirect to the default major version, or
    to the major version named by an ``api_hint`` query parameter
    (``vMAJOR``, ``vMAJOR.MINOR`` or ``vMAJOR.MINOR.PATCH``; ``v01`` names
    ``v1``). The minor and patch versions of a hint are not checked, since
    best-effort serving of the supported major version is allowed.

    :param request: Raw request whose relative path and query are inspected.
    :return: The major-only version segment (for example ``v1``), or ``None`` to serve directly.
    :raises httk.serve.optimade.model.errors.OptimadeError: 400 for a malformed ``api_hint``;
        553 for a hinted major version that is not supported.
    """
    if request.relurl is not None:
        relurl = request.relurl
    else:
        relurl = request.representation.partition('?')[0]
    endpoint_str = relurl.strip("/")
    if endpoint_str in ("", "versions") or _is_url_version_segment(endpoint_str.partition('/')[0]):
        return None

    if request.query is not None:
        query = request.query
    else:
        querystr = request.querystr if request.querystr is not None else urlparse(request.representation).query
        query = dict(parse_qsl(querystr, keep_blank_values=True))
    api_hint = query.get('api_hint')
    if api_hint is None:
        return optimade_default_url_version
    match = _API_HINT_RE.fullmatch(api_hint)
    if match is None:
        raise _bad_parameter(
            'api_hint',
            "api_hint must have the form vMAJOR, vMAJOR.MINOR or vMAJOR.MINOR.PATCH, with at most 4 digits each.",
        )
    major = f"v{int(match.group(1))}"
    if major in optimade_supported_versions:
        return major
    raise OptimadeError(
        "Unsupported api_hint version. Supported versioned base URLs are: "
        + ", ".join("/" + v for v in optimade_supported_versions),
        553,
        "Version Not Supported",
    )


def determine_optimade_version(request: RawRequest) -> str:
    """Determine the OPTIMADE version named by a request path.

    :param request: Raw request whose relative path is inspected.
    :return: Supported API version, using the default when unversioned.
    :raises httk.serve.optimade.model.errors.OptimadeError: If the path names an unsupported version.
    """
    if request.relurl is not None:
        relurl = request.relurl
    else:
        relurl = request.representation.partition('?')[0]

    endpoint = relurl.strip("/")

    potential_optimade_version, _sep, _rest = endpoint.partition('/')

    if _is_url_version_segment(potential_optimade_version):
        if potential_optimade_version in optimade_supported_versions:
            return optimade_supported_versions[potential_optimade_version]
        else:
            raise OptimadeError(
                "Unsupported version requested. Supported versioned base URLs are: "
                + (", ".join(["/" + str(x) for x in optimade_supported_versions])),
                553,
                "Version Not Supported",
            )
    else:
        return optimade_default_version
