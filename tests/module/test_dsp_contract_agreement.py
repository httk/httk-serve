"""Pin the hand-written DSP code against the bundled OpenAPI contract.

`httk.serve.dsp` writes a few facts in Python that the bundled contract
(``src/httk/serve/dsp/schemas/openapi.yaml``) also declares: which DSP error
document ``@type`` an operation produces, which media types the catalogue
policy can select, and which ``(kind, status)`` pairs a protocol error can
carry. An earlier design proposed replacing those with framework
abstractions; that was rejected because DSP is currently the only consumer.
Instead, the hand-written code stays and these tests make it verifiable: they
fail if the code and the contract are ever allowed to drift apart.
"""

import ast
from pathlib import Path

import pytest
from test_dsp_config import config

import httk.serve.dsp as dsp_package
from httk.serve.dsp import DCAT_MEDIA_TYPE, DspProtocolError, MinimalDspCataloguePolicy
from httk.serve.dsp.api import _error_kind
from httk.serve.dsp.validation import dsp_contract


def _schema_kind(schema_id: str) -> str:
    """Derive the DSP area implied by a bundled error schema's ``$id``.

    Every bundled DSP error schema is published under a path segment naming
    its area, e.g. ``.../catalog/catalog-error-schema.json``. That segment is
    exactly one of the ``ErrorKind`` values used throughout the DSP code.
    """
    return schema_id.split("/")[-2]


def test_error_kind_agrees_with_every_contract_declared_error_schema() -> None:
    """`_error_kind` must classify every operation as the contract's declared error kind."""
    contract = dsp_contract()
    schema_kinds: set[str] = set()
    assertions = 0
    for operation in contract.operations:
        for status, contracts in operation.responses.items():
            if status < 400:
                continue
            for _media_type, schema_id in contracts:
                if schema_id is None:
                    continue
                kind = _schema_kind(schema_id)
                schema_kinds.add(kind)
                assert _error_kind(operation.operation_id) == kind, (
                    f"{operation.operation_id} status {status} declares a {kind!r} error schema "
                    f"but _error_kind returns {_error_kind(operation.operation_id)!r}"
                )
                assertions += 1
    # Exhaustiveness: the contract must not reference an error schema kind that this
    # test never checked. If a fourth kind is ever added, this assertion breaks and
    # forces the mapping (and this test) to be extended, rather than silently
    # covering only a subset of the kinds that exist.
    assert schema_kinds == {"catalog", "negotiation", "transfer"}
    assert assertions == 63  # non-trivial and exact: pins the contract's declared error-status count too

    # version_discovery declares NO error response at all, so the loop above contributes
    # zero assertions for it. _error_kind classifies it with the catalogue operations,
    # which also keeps the request scope from treating it as a process operation that
    # needs an authenticated party.
    version_discovery = contract.operation("version_discovery")
    declared_error_statuses = [status for status in version_discovery.responses if status >= 400]
    assert declared_error_statuses == []
    assert _error_kind("version_discovery") == "catalog"


def test_every_process_operation_declares_the_authentication_challenges() -> None:
    """All 12 negotiation and transfer operations declare the gate's 400 and 401 answers."""
    contract = dsp_contract()
    process = [operation for operation in contract.operations if _error_kind(operation.operation_id) != "catalog"]
    assert len(process) == 12
    for operation in process:
        kind = _error_kind(operation.operation_id)
        # The creation path skips the ownership check, so negotiation_request has no 404;
        # transfer_request has one, for an unknown or foreign agreement.
        statuses = (400, 401) if operation.operation_id == "negotiation_request" else (400, 401, 404)
        assert operation.operation_id != "negotiation_request" or operation.response_contracts(404) == ()
        for status in statuses:
            assert {_schema_kind(schema_id) for _media, schema_id in operation.response_contracts(status)} == {kind}, (
                operation.operation_id,
                status,
            )
    for operation in contract.operations:
        if _error_kind(operation.operation_id) == "catalog":
            assert operation.response_contracts(401) == ()
    document = contract.document()
    components = document["components"]["responses"]
    for name in (
        "NegotiationBadRequest",
        "NegotiationUnauthenticated",
        "TransferBadRequest",
        "TransferUnauthenticated",
    ):
        assert set(components[name]["headers"]) == {"WWW-Authenticate"}
    headers = document["components"]["headers"]
    assert headers["WWWAuthenticate"]["required"] is True
    assert headers["WWWAuthenticateOnInvalidRequest"]["required"] is False


def test_success_status_pins_the_dsp_mandated_201_and_200_statuses() -> None:
    """DSP mandates ``201 Created`` for the two process-creation operations.

    ``OpenAPIOperation.success_status`` is the only thing that checks this
    against the contract, so pin one explicit operation-to-status mapping. A
    count plus a value set would miss one operation being swapped for another,
    and a mapping derived from the contract's own keys could not detect an
    operation being added or removed at all.
    """
    contract = dsp_contract()
    statuses = {operation.operation_id: operation.success_status for operation in contract.operations}
    assert statuses == {
        "version_discovery": 200,
        "catalog_request": 200,
        "dataset_request": 200,
        "negotiation_state": 200,
        "negotiation_request": 201,
        "negotiation_counter_request": 200,
        "negotiation_event": 200,
        "agreement_verification": 200,
        "negotiation_termination": 200,
        "transfer_state": 200,
        "transfer_request": 201,
        "transfer_start": 200,
        "transfer_suspension": 200,
        "transfer_completion": 200,
        "transfer_termination": 200,
    }


def test_catalogue_policy_media_types_and_406_are_declared_by_the_contract() -> None:
    """Every media type `select_catalogue_representation` can return is declared, and so is 406."""
    contract = dsp_contract()
    operation = contract.operation("catalog_request")
    policy = MinimalDspCataloguePolicy()
    provider_config = config(dcat_ap_content_negotiation=True)

    plain = policy.select_catalogue_representation(provider_config, "application/json")
    alternate = policy.select_catalogue_representation(provider_config, DCAT_MEDIA_TYPE)
    assert plain.media_type == "application/json"
    assert alternate.media_type == DCAT_MEDIA_TYPE

    declared_media_types = {media_type for media_type, _schema_id in operation.success_contracts}
    assert plain.media_type in declared_media_types
    assert alternate.media_type in declared_media_types

    with pytest.raises(DspProtocolError):
        policy.select_catalogue_representation(config(), DCAT_MEDIA_TYPE)
    assert operation.response_contracts(406) != ()


def _dsp_package_dir() -> Path:
    """Return the directory holding the ``httk.serve.dsp`` package's Python source."""
    return Path(dsp_package.__file__).parent


def _literal_argument[T](node: ast.Call, position: int, keyword: str, kind: type[T]) -> T | None:
    """Read one call argument positionally or by keyword when it is a literal.

    :param node: The call being inspected.
    :param position: Positional index the argument may occupy.
    :param keyword: Keyword name the argument may be passed under instead.
    :param kind: Python type the literal must have.
    :return: The literal value, or ``None`` when it is absent or not a literal.
    """
    if len(node.args) > position:
        argument = node.args[position]
    else:
        argument = next((item.value for item in node.keywords if item.arg == keyword), None)
    if isinstance(argument, ast.Constant) and isinstance(argument.value, kind):
        return argument.value
    return None


def _protocol_error_call_sites(source: str) -> tuple[list[tuple[str, int]], list[int], int]:
    """Statically classify ``DspProtocolError(...)`` calls in one module.

    A call is fully literal when both its ``kind`` and ``status_code``
    arguments are literal constants. Many call sites pass a *runtime* ``kind``
    variable (the enclosing method's own error kind) alongside a *literal*
    status -- those are still checkable against the union of statuses the
    contract declares anywhere, even though the specific kind is unknown
    statically. Only a call whose status itself cannot be read statically is
    genuinely unchecked.

    Both arguments are read positionally or by keyword, so a call written as
    ``DspProtocolError(kind="catalog", status_code=400, ...)`` is checked
    exactly like the positional form rather than counted as unchecked.

    :param source: Python source to scan.
    :return: Fully literal ``(kind, status)`` pairs; literal statuses from
        calls whose ``kind`` argument was not a literal string; and a count of
        calls where even the status could not be determined statically.
    """
    tree = ast.parse(source)
    pairs: list[tuple[str, int]] = []
    status_only: list[int] = []
    fully_skipped = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            name = func.id
        elif isinstance(func, ast.Attribute):
            name = func.attr
        else:
            continue
        if name != "DspProtocolError":
            continue
        kind = _literal_argument(node, 0, "kind", str)
        status = _literal_argument(node, 1, "status_code", int)
        if status is None:
            fully_skipped += 1
        elif kind is None:
            status_only.append(status)
        else:
            pairs.append((kind, status))
    return pairs, status_only, fully_skipped


def test_every_raisable_protocol_error_pair_is_declared() -> None:
    """Every statically-checkable ``DspProtocolError(kind, status, ...)`` call site
    anywhere under ``httk.serve.dsp`` must be declared by the contract.

    Call sites with a literal ``kind`` and ``status`` are checked as an exact
    pair. Call sites with a runtime ``kind`` but a literal ``status`` (e.g.
    ``DspProtocolError(kind, 400, ...)``) are recovered by checking that the
    status alone is declared for *some* operation's error response, which is
    the strongest static claim their non-literal kind allows.
    """
    pairs: list[tuple[str, int]] = []
    status_only: list[int] = []
    fully_skipped = 0
    for path in sorted(_dsp_package_dir().rglob("*.py")):
        file_pairs, file_status_only, file_fully_skipped = _protocol_error_call_sites(path.read_text(encoding="utf-8"))
        pairs += file_pairs
        status_only += file_status_only
        fully_skipped += file_fully_skipped

    assert pairs, "expected to find at least one literal (kind, status) DspProtocolError construction"
    assert status_only, (
        "expected some DspProtocolError(...) calls under httk.serve.dsp to use a non-literal "
        "kind (e.g. a `kind` variable) alongside a literal status, confirming the status-only "
        "recovery path is exercised"
    )
    # Pinned exactly: every DspProtocolError(...) call site under httk.serve.dsp supplies
    # at least a literal status, even where the kind is a runtime variable, except the one
    # in errors.authentication_failed. Its status is the consumer authenticator's answer,
    # which the gate admits only as 400 or 401 (see the test below), and every process
    # operation declares both. If another call site whose status is computed at runtime is
    # ever added, this assertion fails and forces a decision about how to check it, rather
    # than letting it silently join an unbounded, unchecked pile.
    assert fully_skipped == 1

    contract = dsp_contract()
    declared: set[tuple[str, int]] = set()
    declared_statuses: set[int] = set()
    for operation in contract.operations:
        for status, contracts in operation.responses.items():
            if status < 400:
                continue
            for _media_type, schema_id in contracts:
                if schema_id is None:
                    continue
                declared.add((_schema_kind(schema_id), status))
                declared_statuses.add(status)

    for status in status_only:
        assert status in declared_statuses, (
            f"status {status} from a DspProtocolError(kind, {status}, ...) call with a "
            f"non-literal kind is not declared as an error status by any contract operation"
        )

    undeclared = {pair for pair in pairs if pair not in declared}
    # Every statically-checkable DspProtocolError(kind, status, ...) construction under
    # httk.serve.dsp names a (kind, status) pair the contract declares as an error
    # response. There is no gap: the former "callback transition was superseded" race on
    # the automatic-callback delivery paths no longer raises a DspProtocolError at all --
    # it raises DspTransitionSuperseded, which carries no wire status precisely because,
    # by the time it fires, the peer callback has already been delivered and only the
    # local commit lost a race. catalogue.py's three literal call sites ((catalog, 400)
    # and twice (catalog, 406)) are all declared too. This set-equality assertion is what
    # keeps it that way: if any call site ever introduces a (kind, status) pair the
    # contract does not declare, undeclared grows non-empty and this test fails, forcing a
    # decision (declare the status in the contract, or stop modelling it as a protocol
    # error), rather than letting an undeclared status slip toward an OpenAPIContractError
    # at runtime.
    assert undeclared == set()


def test_every_body_operation_declares_the_statuses_the_adapter_can_emit() -> None:
    """The shared adapter answers a request error with 400, or 413 for an oversized body.

    Both are declared, with the area's error schema, on every operation that
    reads a request body. The request boundary answers an oversized body first,
    outside the contract, but the adapter's own 413 remains declared for an
    application whose boundary is removed.
    """
    contract = dsp_contract()
    body_operations = [operation for operation in contract.operations if operation.request_schema is not None]
    assert len(body_operations) == 11
    for operation in body_operations:
        kind = _error_kind(operation.operation_id)
        for status in (400, 413):
            contracts = operation.response_contracts(status)
            assert [(media, _schema_kind(schema)) for media, schema in contracts if schema is not None] == [
                ("application/json", kind)
            ], (operation.operation_id, status)


def test_exactly_the_operations_that_store_schedule_or_wait_declare_429_with_retry_after() -> None:
    """A 429 with ``Retry-After`` answers only where a process is stored, a callback scheduled or one waited for.

    These are the two creation operations (process limits and the first automatic
    callback) and the agreement verification (the finalization callback). No other
    operation schedules an automatic callback. A transfer request and a consumer's
    resume (``transfer_start``) also answer 429 when the agreement store cannot be
    read. Every consumer message to an existing process answers 429 when a provider
    callback of the process is still in flight after a bounded wait; the remaining
    operations (discovery, catalogue, dataset and state reads) answer none.
    """
    contract = dsp_contract()
    declaring = {operation.operation_id for operation in contract.operations if operation.response_contracts(429)}
    assert declaring == {
        "negotiation_request",
        "negotiation_counter_request",
        "negotiation_event",
        "agreement_verification",
        "negotiation_termination",
        "transfer_request",
        "transfer_start",
        "transfer_suspension",
        "transfer_completion",
        "transfer_termination",
    }
    for operation_id in declaring:
        operation = contract.operation(operation_id)
        kind = _error_kind(operation_id)
        contracts = operation.response_contracts(429)
        assert [(media, _schema_kind(schema)) for media, schema in contracts if schema is not None] == [
            ("application/json", kind)
        ]
    document = contract.document()
    responses = document["components"]["responses"]
    for name in ("NegotiationTooManyRequests", "TransferTooManyRequests"):
        assert responses[name]["headers"] == {"Retry-After": {"$ref": "#/components/headers/RetryAfter"}}
    retry_after = document["components"]["headers"]["RetryAfter"]
    assert retry_after["required"] is True
    assert retry_after["schema"] == {"type": "integer", "minimum": 0}
