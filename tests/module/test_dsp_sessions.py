"""Consumer binding over HTTP: anonymous-session tokens, RFC 6750 challenges and uniform 404s."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Self

import pytest
from httk.core import Dataset, DatasetDistribution
from starlette.testclient import TestClient
from starlette.types import Receive, Scope, Send
from test_dsp_config import config, publication

from httk.serve import ASGIAppMount, compose_asgi_apps
from httk.serve.dsp import (
    DSP_2025_1_SPECIFICATION,
    DSP_CONTEXT,
    DspDatasetPublication,
    DspProtocolError,
    DspProvider,
    DspPublicationRecord,
    JsonValue,
    SingleProcessMemoryStateHandler,
    create_dsp_app,
)
from httk.serve.dsp.validation import dsp_contract
from httk.serve.http import (
    ANONYMOUS_SESSION_PROTOCOL,
    AnonymousSessions,
    SessionIdentity,
    create_anonymous_session_app,
)

BASE = "https://provider.example"
KEY = bytes(range(32, 64))
START = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
ONE = publication("one")
TWO = publication("two")
DATASET = ONE.dataset.id
JSON_FORMAT = ONE.file_format
CALLBACK = "https://consumer.example/callback"
MISSING = "urn:uuid:00000000-0000-4000-8000-000000000000"
ERROR_SCHEMAS = {
    "CatalogError": "https://w3id.org/dspace/2025/1/catalog/catalog-error-schema.json",
    "ContractNegotiationError": "https://w3id.org/dspace/2025/1/negotiation/contract-negotiation-error-schema.json",
    "TransferError": "https://w3id.org/dspace/2025/1/transfer/transfer-error-schema.json",
}
OFFER: dict[str, JsonValue] = {
    "@id": ONE.offer_id,
    "@type": "Offer",
    "target": DATASET,
    "permission": [{"action": "use"}],
}


def _message(type_name: str, **members: JsonValue) -> dict[str, JsonValue]:
    return {"@context": [DSP_CONTEXT], "@type": type_name, **members}


def _wire(response, *, ignore: tuple[str, ...] = ()) -> tuple[object, ...]:
    """Return what a client can observe of a response, for byte-for-byte comparisons.

    Every header but ``date`` and ``server`` counts, so a difference in any of them shows.
    """
    skipped = {"date", "server", *ignore}
    headers = sorted((name, value) for name, value in response.headers.multi_items() if name not in skipped)
    return (response.status_code, response.content, tuple(headers))


def _validated_error(response) -> dict[str, JsonValue]:
    """Return a JSON DSP error body after validating it against its vendored schema."""
    assert response.headers["content-type"] == "application/json"
    document = response.json()
    dsp_contract().validate(ERROR_SCHEMAS[document["@type"]], document)
    return document


def _internal_error(type_name: str, *, process: bool = False) -> dict[str, JsonValue]:
    """The JSON 500 document; in a process area both process identifiers are empty, whatever the route held."""
    document: dict[str, JsonValue] = {
        "@context": [DSP_CONTEXT],
        "@type": type_name,
        "reason": ["internal error"],
        "code": "internal-error",
    }
    if process:
        document |= {"providerPid": "", "consumerPid": ""}
    return document


def _moved_one(access_url: str) -> DspDatasetPublication:
    """Dataset ``one`` republished in its JSON format at another access URL."""
    distribution = ONE.dataset.distributions[0]
    return DspDatasetPublication(
        Dataset(
            DATASET,
            ONE.dataset.title,
            ONE.dataset.description,
            ONE.dataset.publisher_id,
            ONE.dataset.publisher_name,
            (
                DatasetDistribution(
                    id=distribution.id,
                    access_url=access_url,
                    format_iri=distribution.format_iri,
                    media_type_iri=distribution.media_type_iri,
                ),
            ),
        ),
        offer_id=ONE.offer_id,
    )


def _data_address(endpoint: str) -> dict[str, JsonValue]:
    return {"@type": "DataAddress", "endpointType": "https://w3id.org/idsa/v4.1/HTTP", "endpoint": endpoint}


def _csv_one() -> DspDatasetPublication:
    """Dataset ``one`` republished with a CSV distribution, so its transfer format changes."""
    return DspDatasetPublication(
        Dataset(
            DATASET,
            ONE.dataset.title,
            ONE.dataset.description,
            ONE.dataset.publisher_id,
            ONE.dataset.publisher_name,
            (DatasetDistribution(id=ONE.distribution_id, access_url=f"{BASE}/data/one.csv"),),
        ),
        offer_id=ONE.offer_id,
    )


@dataclass
class Harness:
    """One DSP provider mounted at ``/dsp`` with a session endpoint, a settable clock and recorded callbacks."""

    now: datetime = START
    fail_callbacks: bool = False
    callbacks: list[tuple[str, dict[str, JsonValue]]] = field(default_factory=list)

    def __post_init__(self) -> None:
        async def sender(url: str, message: dict[str, JsonValue]) -> int:
            self.callbacks.append((url, message))
            return 503 if self.fail_callbacks else 204

        self.sessions = AnonymousSessions(key=KEY, clock=lambda: self.now)
        self.provider = DspProvider(
            config(dsp_mount="/dsp"),
            publications=(DspPublicationRecord(dataset=ONE), DspPublicationRecord(dataset=TWO)),
            authenticator=self.sessions,
            state=SingleProcessMemoryStateHandler(),
            callback_sender=sender,
        )
        self.dsp_app = create_dsp_app(self.provider, endpoints={"session": create_anonymous_session_app(self.sessions)})
        self.app = compose_asgi_apps([ASGIAppMount("/dsp", self.dsp_app)])
        self.client = TestClient(self.app, base_url=BASE, follow_redirects=False)

    def __enter__(self) -> Self:
        self.client.__enter__()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.client.__exit__(*exc_info)

    def republish(self, *publications: DspDatasetPublication) -> None:
        """Replace the inline publications, as a live store change would."""
        self.provider._inline_publications = tuple(DspPublicationRecord(dataset=item) for item in publications)

    def token(self) -> str:
        response = self.client.post("/dsp/session")
        assert response.status_code == 200
        return response.json()["access_token"]

    def identity(self, token: str) -> str:
        identity = self.sessions.authenticate(f"Bearer {token}")
        assert identity is not None
        return identity.party

    def drain(self) -> None:
        self.client.portal.call(self.provider.drain_automatic)  # type: ignore[union-attr]

    def call(self, action: Callable[[], object]) -> None:
        async def run() -> None:
            await action()  # type: ignore[misc]

        self.client.portal.call(run)  # type: ignore[union-attr]

    def negotiate(
        self, token: str, consumer_pid: str = "c1", *, automatic: bool = True, offer: dict[str, JsonValue] = OFFER
    ) -> str:
        self.provider.automatic_progression = automatic
        response = self.client.post(
            "/dsp/2025-1/negotiations/request",
            json=_message("ContractRequestMessage", consumerPid=consumer_pid, callbackAddress=CALLBACK, offer=offer),
            headers=_bearer(token),
        )
        assert response.status_code == 201, response.text
        self.drain()
        return response.json()["providerPid"]

    def finalize(self, token: str, consumer_pid: str = "c1") -> tuple[str, str]:
        """Negotiate, verify and finalize through HTTP; return the process and agreement identifiers."""
        pid = self.negotiate(token, consumer_pid)
        agreement = self.callbacks[-1][1]["agreement"]
        assert isinstance(agreement, dict)
        response = self.client.post(
            f"/dsp/2025-1/negotiations/{pid}/agreement/verification",
            json=_message("ContractAgreementVerificationMessage", providerPid=pid, consumerPid=consumer_pid),
            headers=_bearer(token),
        )
        assert response.status_code == 200, response.text
        self.drain()
        assert self.negotiation_state(token, pid) == "FINALIZED"
        return pid, str(agreement["@id"])

    def transfer(self, token: str, agreement: str, consumer_pid: str = "t1", *, automatic: bool = True):
        self.provider.automatic_progression = automatic
        response = self.client.post(
            "/dsp/2025-1/transfers/request",
            json=_message(
                "TransferRequestMessage",
                consumerPid=consumer_pid,
                callbackAddress=CALLBACK,
                agreementId=agreement,
                format=JSON_FORMAT,
            ),
            headers=_bearer(token),
        )
        self.drain()
        return response

    def negotiation_state(self, token: str, pid: str) -> str:
        response = self.client.get(f"/dsp/2025-1/negotiations/{pid}", headers=_bearer(token))
        assert response.status_code == 200, response.text
        return response.json()["state"]

    def transfer_state(self, token: str, pid: str) -> str:
        response = self.client.get(f"/dsp/2025-1/transfers/{pid}", headers=_bearer(token))
        assert response.status_code == 200, response.text
        return response.json()["state"]


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _expired_token() -> str:
    """A token under the harness key that expired before the harness clock starts."""
    issued = AnonymousSessions(key=KEY, lifetime=timedelta(seconds=60), clock=lambda: START - timedelta(hours=1))
    return issued.issue()


def _tampered(token: str) -> str:
    middle = len(token) // 2
    return token[:middle] + ("A" if token[middle] != "A" else "B") + token[middle + 1 :]


def test_full_http_flow_with_a_session_token_binds_the_agreement_to_the_session() -> None:
    """Automatic agreement, verification, finalization, transfer request and start, all through HTTP."""
    with Harness() as harness:
        token = harness.token()
        pid, agreement_id = harness.finalize(token)
        agreement = next(message for _url, message in harness.callbacks if "agreement" in message)["agreement"]
        assert isinstance(agreement, dict)
        assert agreement["assignee"] == harness.identity(token)
        assert agreement["assignee"] != token and token not in str(harness.callbacks)
        assert [message["@type"] for _url, message in harness.callbacks] == [
            "ContractAgreementMessage",
            "ContractNegotiationEventMessage",
        ]
        response = harness.transfer(token, agreement_id)
        assert response.status_code == 201, response.text
        assert response.headers["cache-control"] == "no-store"
        transfer = response.json()["providerPid"]
        assert transfer.startswith("urn:uuid:") and "/" not in transfer
        assert harness.transfer_state(token, transfer) == "STARTED"
        start = harness.callbacks[-1][1]
        assert start["@type"] == "TransferStartMessage"
        assert start["dataAddress"] == {
            "@type": "DataAddress",
            "endpointType": "https://w3id.org/idsa/v4.1/HTTP",
            "endpoint": f"{BASE}/data/one.json",
        }
        assert pid != transfer
        # The gate hands the session's expiry to the creation operations, which record it.
        expires_at = harness.sessions.authenticate(f"Bearer {token}").expires_at  # type: ignore[union-attr]
        state = harness.provider._state
        assert state._core._negotiations[pid].consumer == harness.identity(token)
        assert state._core._negotiations[pid].consumer_expires_at == expires_at
        assert state._core._transfers[transfer].consumer_expires_at == expires_at


_NEGOTIATION_EVENT = _message(
    "ContractNegotiationEventMessage", providerPid="{pid}", consumerPid="c1", eventType="ACCEPTED"
)
_TRANSFER_COMPLETION = _message("TransferCompletionMessage", providerPid="{pid}", consumerPid="t1")


_REALM = f'Bearer realm="{ANONYMOUS_SESSION_PROTOCOL}"'
_REQUIRED = (401, _REALM, "authentication-required")
_INVALID = (
    401,
    f'{_REALM}, error="invalid_token", error_description="the access token is not a valid anonymous-session token"',
    "invalid_token",
)
_EXPIRED = (
    401,
    f'{_REALM}, error="invalid_token", error_description="the access token expired; obtain a new session"',
    "invalid_token",
)
_DUPLICATED = (
    400,
    f'{_REALM}, error="invalid_request", error_description="send exactly one Authorization field"',
    "invalid_request",
)
_EMPTY = (
    400,
    f'{_REALM}, error="invalid_request", error_description="the Bearer credential holds no token"',
    "invalid_request",
)


def _request(endpoint: str, negotiation: str, transfer: str, agreement: str):
    return {
        "negotiation_request": (
            "POST",
            "/dsp/2025-1/negotiations/request",
            _message("ContractRequestMessage", consumerPid="c9", callbackAddress=CALLBACK, offer=OFFER),
        ),
        "negotiation_state": ("GET", f"/dsp/2025-1/negotiations/{negotiation}", None),
        "negotiation_event": (
            "POST",
            f"/dsp/2025-1/negotiations/{negotiation}/events",
            {**_NEGOTIATION_EVENT, "providerPid": negotiation, "consumerPid": "c2"},
        ),
        "transfer_request": (
            "POST",
            "/dsp/2025-1/transfers/request",
            _message(
                "TransferRequestMessage",
                consumerPid="t9",
                callbackAddress=CALLBACK,
                agreementId=agreement,
                format=JSON_FORMAT,
            ),
        ),
        "transfer_state": ("GET", f"/dsp/2025-1/transfers/{transfer}", None),
        "transfer_completion": (
            "POST",
            f"/dsp/2025-1/transfers/{transfer}/completion",
            {**_TRANSFER_COMPLETION, "providerPid": transfer},
        ),
    }[endpoint]


_ENDPOINTS = [
    "negotiation_request",
    "negotiation_state",
    "negotiation_event",
    "transfer_request",
    "transfer_state",
    "transfer_completion",
]


@pytest.mark.parametrize("endpoint", _ENDPOINTS)
def test_authentication_failures_get_an_rfc6750_challenge_that_ignores_the_addressed_process(endpoint: str) -> None:
    """Missing, foreign-scheme, malformed, tampered, expired or duplicated authorizations (RFC 6750, Section 3).

    The answer is the same whether the addressed process exists or not, and comes before the body is read.
    """
    with Harness() as harness, Harness() as empty:
        owner = harness.token()
        foreign = harness.token()
        _pid, agreement = harness.finalize(owner)
        transfer = harness.transfer(owner, agreement).json()["providerPid"]
        negotiation = harness.negotiate(owner, "c2")
        method, path, body = _request(endpoint, negotiation, transfer, agreement)
        variants: list[tuple[list[tuple[str, str]], tuple[int, str, str]]] = [
            ([], _REQUIRED),
            ([("Authorization", "")], _REQUIRED),
            ([("Authorization", owner)], _REQUIRED),
            ([("Authorization", f"Basic {owner}")], _REQUIRED),
            ([("Authorization", "Bearer")], _EMPTY),
            ([("Authorization", "bearer \t ")], _EMPTY),
            ([("Authorization", f"Bearer\t{owner}")], _INVALID),
            ([("Authorization", f"Bearer {owner}x")], _INVALID),
            ([("Authorization", f"bearer {_tampered(owner)}")], _INVALID),
            ([("Authorization", f"Bearer {_expired_token()}")], _EXPIRED),
            ([("Authorization", f"Bearer {owner}"), ("Authorization", f"Bearer {owner}")], _DUPLICATED),
            ([("Authorization", ""), ("Authorization", f"Bearer {owner}")], _DUPLICATED),
            ([("Authorization", f"Bearer {owner}"), ("Authorization", f"Bearer {foreign}")], _DUPLICATED),
        ]
        callbacks = len(harness.callbacks)
        for headers, (status, challenge, code) in variants:
            responses = [harness.client.request(method, path, json=body, headers=headers)]
            responses.append(empty.client.request(method, path, json=body, headers=headers))
            if method == "POST":
                responses.append(
                    harness.client.post(
                        path, content=b"{not json", headers=[*headers, ("Content-Type", "application/json")]
                    )
                )
            assert len({_wire(response) for response in responses}) == 1, headers
            response = responses[0]
            assert response.status_code == status, (headers, response.text)
            assert response.headers["www-authenticate"] == challenge
            assert response.headers["cache-control"] == "no-store"
            document = _validated_error(response)
            assert document["code"] == code
            assert document["consumerPid"] == ""
        harness.drain()
        assert len(harness.callbacks) == callbacks
        assert harness.negotiation_state(owner, negotiation) == "AGREED"
        assert harness.transfer_state(owner, transfer) == "STARTED"


@pytest.mark.parametrize("endpoint", [endpoint for endpoint in _ENDPOINTS if endpoint != "negotiation_request"])
def test_an_authenticated_party_gets_the_same_404_for_foreign_and_unknown_processes(endpoint: str) -> None:
    """DSP: "If the client is not authorized, the Consumer or Provider MUST return an HTTP 404 (Not Found) response"."""
    with Harness() as harness, Harness() as empty:
        owner = harness.token()
        foreign = harness.token()
        _pid, agreement = harness.finalize(owner)
        transfer = harness.transfer(owner, agreement).json()["providerPid"]
        negotiation = harness.negotiate(owner, "c2")
        method, path, body = _request(endpoint, negotiation, transfer, agreement)
        callbacks = len(harness.callbacks)
        # A foreign session, and the owner's own session where the process or agreement does not exist.
        responses = [
            harness.client.request(method, path, json=body, headers=_bearer(foreign)),
            empty.client.request(method, path, json=body, headers=_bearer(owner)),
        ]
        if endpoint == "transfer_request":
            assert isinstance(body, dict)
            responses.append(
                harness.client.request(method, path, json={**body, "agreementId": MISSING}, headers=_bearer(owner))
            )
        elif method == "POST":
            # The ownership check runs before body validation: a malformed body is a 404, not a 400.
            responses.append(
                harness.client.post(
                    path, content=b"{not json", headers={**_bearer(foreign), "Content-Type": "application/json"}
                )
            )
        for response in responses:
            assert response.status_code == 404, response.text
            assert response.headers["cache-control"] == "no-store"
            assert "www-authenticate" not in response.headers
            document = _validated_error(response)
            assert document["code"] == "not-found"
            assert document["consumerPid"] == ""
        assert len({_wire(response) for response in responses}) == 1
        harness.drain()
        assert len(harness.callbacks) == callbacks
        assert harness.negotiation_state(owner, negotiation) == "AGREED"
        assert harness.transfer_state(owner, transfer) == "STARTED"


@dataclass(frozen=True)
class _Case:
    operation: str
    method: str
    path: str
    body: dict[str, JsonValue] | None
    setup: str

    @property
    def provider_method(self) -> str:
        """Name of the provider operation the route binds."""
        return {
            "negotiation_state": "get_negotiation",
            "negotiation_counter_request": "counter_request",
            "negotiation_event": "negotiation_event",
            "agreement_verification": "verify_agreement",
            "negotiation_termination": "receive_negotiation_termination",
            "negotiation_termination_out_of_sync": "receive_negotiation_termination",
            "transfer_state": "get_transfer",
            "transfer_start": "resume_transfer",
            "transfer_suspension": "receive_transfer_suspension",
            "transfer_completion": "receive_transfer_completion",
            "transfer_termination": "receive_transfer_termination",
            "transfer_termination_out_of_sync": "receive_transfer_termination",
        }[self.operation]


_CASES = [
    _Case("negotiation_state", "GET", "/dsp/2025-1/negotiations/{pid}", None, "agreed"),
    _Case(
        "negotiation_counter_request",
        "POST",
        "/dsp/2025-1/negotiations/{pid}/request",
        _message("ContractRequestMessage", providerPid="{pid}", consumerPid="c1", offer=OFFER),
        "offered",
    ),
    _Case("negotiation_event", "POST", "/dsp/2025-1/negotiations/{pid}/events", _NEGOTIATION_EVENT, "offered"),
    _Case(
        "agreement_verification",
        "POST",
        "/dsp/2025-1/negotiations/{pid}/agreement/verification",
        _message("ContractAgreementVerificationMessage", providerPid="{pid}", consumerPid="c1"),
        "agreed",
    ),
    _Case(
        "negotiation_termination",
        "POST",
        "/dsp/2025-1/negotiations/{pid}/termination",
        _message("ContractNegotiationTerminationMessage", providerPid="{pid}", consumerPid="c1", code="stop"),
        "agreed",
    ),
    _Case(
        "negotiation_termination_out_of_sync",
        "POST",
        "/dsp/2025-1/negotiations/{pid}/termination",
        _message("ContractNegotiationTerminationMessage", providerPid="{pid}", consumerPid="c1", code="stop"),
        "negotiation_out_of_sync",
    ),
    _Case("transfer_state", "GET", "/dsp/2025-1/transfers/{pid}", None, "started"),
    _Case(
        "transfer_start",
        "POST",
        "/dsp/2025-1/transfers/{pid}/start",
        _message("TransferStartMessage", providerPid="{pid}", consumerPid="t1"),
        "suspended",
    ),
    _Case(
        "transfer_suspension",
        "POST",
        "/dsp/2025-1/transfers/{pid}/suspension",
        _message("TransferSuspensionMessage", providerPid="{pid}", consumerPid="t1", code="pause"),
        "started",
    ),
    _Case("transfer_completion", "POST", "/dsp/2025-1/transfers/{pid}/completion", _TRANSFER_COMPLETION, "started"),
    _Case(
        "transfer_termination",
        "POST",
        "/dsp/2025-1/transfers/{pid}/termination",
        _message("TransferTerminationMessage", providerPid="{pid}", consumerPid="t1", code="stop"),
        "started",
    ),
    _Case(
        "transfer_termination_out_of_sync",
        "POST",
        "/dsp/2025-1/transfers/{pid}/termination",
        _message("TransferTerminationMessage", providerPid="{pid}", consumerPid="t1", code="stop"),
        "transfer_out_of_sync",
    ),
]


def _prepare(harness: Harness, owner: str, setup: str) -> tuple[str, Callable[[], str]]:
    """Bring one of the owner's processes into the case's state; return its identifier and a state reader."""
    provider = harness.provider
    if setup in {"agreed", "offered", "negotiation_out_of_sync"}:
        pid = harness.negotiate(owner, automatic=setup == "agreed")
        if setup == "offered":
            harness.call(lambda: provider.send_offer(pid))
        elif setup == "negotiation_out_of_sync":
            harness.fail_callbacks = True
            with pytest.raises(DspProtocolError):
                harness.call(lambda: provider.send_agreement(pid))
            harness.fail_callbacks = False
        return pid, lambda: harness.negotiation_state(owner, pid)
    _negotiation, agreement = harness.finalize(owner)
    response = harness.transfer(owner, agreement, automatic=setup != "transfer_out_of_sync")
    assert response.status_code == 201, response.text
    pid = response.json()["providerPid"]
    if setup == "suspended":
        harness.call(lambda: provider.suspend_transfer(pid))
    elif setup == "transfer_out_of_sync":
        harness.fail_callbacks = True
        with pytest.raises(DspProtocolError):
            harness.call(lambda: provider.start_transfer(pid))
        harness.fail_callbacks = False
    return pid, lambda: harness.transfer_state(owner, pid)


@pytest.mark.parametrize("case", _CASES, ids=[case.operation for case in _CASES])
def test_consumer_operations_only_reach_the_owners_processes(case: _Case) -> None:
    """A second session gets the unknown-process 404 on every operation, and the process is untouched."""
    with Harness() as harness, Harness() as empty:
        owner, foreign = harness.token(), harness.token()
        pid, state = _prepare(harness, owner, case.setup)
        before, callbacks = state(), len(harness.callbacks)
        out_of_sync = case.setup.endswith("out_of_sync")
        path = case.path.format(pid=pid)
        body = None if case.body is None else {**case.body, "providerPid": pid}
        refused = harness.client.request(case.method, path, json=body, headers=_bearer(foreign))
        unknown = empty.client.request(case.method, path, json=body, headers=_bearer(foreign))
        assert refused.status_code == unknown.status_code == 404
        assert _wire(refused) == _wire(unknown)
        # Neither the route's provider process segment nor the body's identifiers are echoed.
        assert (_validated_error(refused)["providerPid"], refused.json()["consumerPid"]) == ("", "")
        # The provider refuses another party on its own, without the HTTP gate.
        method = getattr(harness.provider, case.provider_method)
        arguments = (pid,) if body is None else (pid, body)
        with pytest.raises(DspProtocolError) as refusal:
            harness.call(lambda: method(*arguments, consumer=harness.identity(foreign)))
        assert refusal.value.status_code == 404
        assert refusal.value.as_document() == refused.json()
        harness.drain()
        assert state() == before
        assert len(harness.callbacks) == callbacks
        # The owner's identical request is accepted.
        accepted = harness.client.request(case.method, path, json=body, headers=_bearer(owner))
        assert accepted.status_code == 200, accepted.text
        if out_of_sync:
            assert state() == "TERMINATED"


def test_foreign_verification_never_finalizes() -> None:
    with Harness() as harness:
        owner, foreign = harness.token(), harness.token()
        pid = harness.negotiate(owner)
        callbacks = len(harness.callbacks)
        refused = harness.client.post(
            f"/dsp/2025-1/negotiations/{pid}/agreement/verification",
            json=_message("ContractAgreementVerificationMessage", providerPid=pid, consumerPid="c1"),
            headers=_bearer(foreign),
        )
        assert refused.status_code == 404
        harness.drain()
        assert harness.negotiation_state(owner, pid) == "AGREED"
        assert len(harness.callbacks) == callbacks


def test_transfers_are_bound_to_the_agreements_session() -> None:
    with Harness() as harness:
        alice, bob = harness.token(), harness.token()
        _pid, alices = harness.finalize(alice)
        _other, bobs = harness.finalize(bob)
        stolen = harness.transfer(bob, alices, "1")
        unknown = harness.transfer(bob, MISSING, "1")
        assert stolen.status_code == unknown.status_code == 404
        assert _wire(stolen) == _wire(unknown)
        first = harness.transfer(alice, alices, "1")
        second = harness.transfer(bob, bobs, "1")
        assert first.status_code == second.status_code == 201
        assert first.json()["providerPid"] != second.json()["providerPid"]
        # An identical retry by the same session recovers its original process and repeats its start;
        # another session's transfer with the same consumerPid is never recovered.
        callbacks = len(harness.callbacks)
        retry = harness.transfer(alice, alices, "1")
        assert retry.status_code == 201
        assert retry.json() == {**first.json(), "state": "STARTED"}
        assert len(harness.callbacks) == callbacks + 1
        assert harness.callbacks[-1][1]["@type"] == "TransferStartMessage"
        assert harness.callbacks[-1][1]["providerPid"] == first.json()["providerPid"]
        assert harness.transfer(bob, alices, "2").status_code == 404
        # Reusing one's own consumerPid for different values is a conflicting duplicate.
        _again, alices_second = harness.finalize(alice, "c2")
        conflict = harness.transfer(alice, alices_second, "1")
        assert conflict.status_code == 400
        assert _validated_error(conflict)["code"] == "duplicate-process"


def test_a_second_session_negotiates_independently() -> None:
    with Harness() as harness:
        alice, bob = harness.token(), harness.token()
        first = harness.negotiate(alice, "1")
        second = harness.negotiate(bob, "1")
        assert first != second
        agreements = [message["agreement"] for _url, message in harness.callbacks if "agreement" in message]
        assert [agreement["assignee"] for agreement in agreements] == [  # type: ignore[index]
            harness.identity(alice),
            harness.identity(bob),
        ]


def test_lowercase_scheme_and_garbage_on_open_endpoints() -> None:
    with Harness() as harness:
        token = harness.token()
        pid = harness.negotiate(token)
        lowercase = harness.client.get(f"/dsp/2025-1/negotiations/{pid}", headers={"Authorization": f"bearer {token}"})
        assert lowercase.status_code == 200
        garbage = {"Authorization": "Bearer !!! garbage"}
        for response in (
            harness.client.get("/dsp/.well-known/dspace-version", headers=garbage),
            harness.client.post("/dsp/2025-1/catalog/request", json=_message("CatalogRequestMessage"), headers=garbage),
            harness.client.get(f"/dsp/2025-1/catalog/datasets/{DATASET}", headers=garbage),
            harness.client.post("/dsp/2025-1/catalog/request", json=_message("CatalogRequestMessage")),
        ):
            assert response.status_code == 200, response.text
            assert "cache-control" not in response.headers


def test_version_discovery_and_catalogue_advertise_the_identity_bound_provider() -> None:
    with Harness() as harness:
        document = harness.client.get("/dsp/.well-known/dspace-version").json()
        catalogue = harness.client.post("/dsp/2025-1/catalog/request", json=_message("CatalogRequestMessage")).json()
    dsp_contract().validate("https://w3id.org/dspace/2025/1/common/protocol-version-schema.json", document)
    (entry,) = document["protocolVersions"]
    assert entry["auth"] == {"protocol": ANONYMOUS_SESSION_PROTOCOL, "version": "1"}
    (service,) = catalogue["service"]
    assert {"@id": DSP_2025_1_SPECIFICATION, "@type": "dct:Standard"} in service["dct:conformsTo"]


def test_scope_rejects_unauthenticated_process_requests_without_the_gate() -> None:
    """Defence in depth: the request scope supplies no party, so no process operation runs."""
    with Harness() as harness:
        token = harness.token()
        pid = harness.negotiate(token)
        gated = harness.client.get(f"/dsp/2025-1/negotiations/{pid}", headers=_bearer(harness.token()))
    app = create_dsp_app(harness.provider)
    app.user_middleware.clear()
    with TestClient(app, raise_server_exceptions=False) as client:
        bare = client.get(f"/2025-1/negotiations/{pid}")
        request = client.post(
            "/2025-1/negotiations/request",
            json=_message("ContractRequestMessage", consumerPid="c9", callbackAddress=CALLBACK, offer=OFFER),
        )
    assert bare.status_code == 404
    # The removed gate is what adds Cache-Control: no-store; everything else is identical.
    assert _wire(bare) == _wire(gated, ignore=("cache-control",))
    # The creation path declares no 404, so its refusal is an internal error; nothing is created.
    assert request.status_code == 500
    assert _validated_error(request) == _internal_error("ContractNegotiationError", process=True)
    assert request.headers["cache-control"] == "no-store"
    assert list(harness.provider._state._core._negotiations) == [pid]


def test_verification_refuses_an_agreement_whose_dataset_left_the_catalogue() -> None:
    """DSP: a Provider MUST respond with an error if the Agreement cannot be validated."""
    with Harness() as harness:
        token = harness.token()
        pid = harness.negotiate(token)
        callbacks = len(harness.callbacks)
        harness.republish(TWO)
        response = harness.client.post(
            f"/dsp/2025-1/negotiations/{pid}/agreement/verification",
            json=_message("ContractAgreementVerificationMessage", providerPid=pid, consumerPid="c1"),
            headers=_bearer(token),
        )
        assert response.status_code == 400
        assert _validated_error(response)["code"] == "invalid-agreement"
        harness.drain()
        assert harness.negotiation_state(token, pid) == "AGREED"
        assert len(harness.callbacks) == callbacks


def test_verification_with_no_published_dataset_is_an_invalid_agreement() -> None:
    """An empty publication source serves nothing; an invalid one is still an internal error."""
    with Harness() as harness:
        token = harness.token()
        pid = harness.negotiate(token)
        callbacks = len(harness.callbacks)
        harness.republish()
        verification = _message("ContractAgreementVerificationMessage", providerPid=pid, consumerPid="c1")
        path = f"/dsp/2025-1/negotiations/{pid}/agreement/verification"
        response = harness.client.post(path, json=verification, headers=_bearer(token))
        assert response.status_code == 400, response.text
        assert _validated_error(response)["code"] == "invalid-agreement"
        harness.drain()
        assert harness.negotiation_state(token, pid) == "AGREED"
        assert len(harness.callbacks) == callbacks
        # Two publications of one dataset are an invalid source, not an empty one.
        harness.republish(ONE, ONE)
        with TestClient(harness.app, base_url=BASE, raise_server_exceptions=False) as client:
            failed = client.post(path, json=verification, headers=_bearer(token))
        assert failed.status_code == 500
        assert _validated_error(failed) == _internal_error("ContractNegotiationError", process=True)
        assert failed.headers["cache-control"] == "no-store"
        assert harness.negotiation_state(token, pid) == "AGREED"


def test_a_negotiation_request_with_no_published_dataset_is_an_invalid_offer() -> None:
    with Harness() as harness:
        token = harness.token()
        harness.republish()
        response = harness.client.post(
            "/dsp/2025-1/negotiations/request",
            json=_message("ContractRequestMessage", consumerPid="c1", callbackAddress=CALLBACK, offer=OFFER),
            headers=_bearer(token),
        )
        assert response.status_code == 400, response.text
        assert _validated_error(response)["code"] == "invalid-offer"
        assert harness.provider._state._core._negotiations == {}


def test_a_transfer_with_no_published_dataset_is_an_invalid_agreement() -> None:
    with Harness() as harness:
        token = harness.token()
        _pid, agreement = harness.finalize(token)
        pending = harness.transfer(token, agreement, "t1", automatic=False)
        assert pending.status_code == 201, pending.text
        transfer = pending.json()["providerPid"]
        callbacks = len(harness.callbacks)
        harness.republish()
        response = harness.transfer(token, agreement, "t2")
        assert response.status_code == 400, response.text
        assert _validated_error(response)["code"] == "invalid-agreement"
        assert list(harness.provider._state._core._transfers) == [transfer]
        provider = harness.provider
        with pytest.raises(DspProtocolError) as refusal:
            harness.call(lambda: provider.start_transfer(transfer))
        assert (refusal.value.status_code, refusal.value.code) == (400, "invalid-agreement")
        assert harness.transfer_state(token, transfer) == "REQUESTED"
        assert len(harness.callbacks) == callbacks


def test_start_messages_carry_the_live_data_address_of_the_served_distribution() -> None:
    """The data address is built at start time, from the distribution served then."""
    with Harness() as harness:
        token = harness.token()
        _pid, agreement = harness.finalize(token)
        pending = harness.transfer(token, agreement, automatic=False)
        assert pending.status_code == 201, pending.text
        transfer = pending.json()["providerPid"]
        provider = harness.provider
        harness.republish(_moved_one(f"{BASE}/data/moved.json"), TWO)
        harness.call(lambda: provider.start_transfer(transfer))
        start = harness.callbacks[-1][1]
        assert start["@type"] == "TransferStartMessage"
        assert start["dataAddress"] == _data_address(f"{BASE}/data/moved.json")
        harness.call(lambda: provider.suspend_transfer(transfer))
        harness.republish(_moved_one(f"{BASE}/data/again.json"), TWO)
        harness.call(lambda: provider.start_transfer(transfer))
        resumed = harness.callbacks[-1][1]
        assert resumed["@type"] == "TransferStartMessage"
        assert resumed["dataAddress"] == _data_address(f"{BASE}/data/again.json")
        assert harness.transfer_state(token, transfer) == "STARTED"


@pytest.mark.parametrize("change", ["format", "withdrawn"])
def test_a_transfer_is_not_started_for_a_dataset_no_longer_served_in_its_format(change: str) -> None:
    with Harness() as harness:
        token = harness.token()
        _pid, agreement = harness.finalize(token)
        pending = harness.transfer(token, agreement, automatic=False)
        assert pending.status_code == 201, pending.text
        transfer = pending.json()["providerPid"]
        harness.republish(*((_csv_one(), TWO) if change == "format" else (TWO,)))
        callbacks = len(harness.callbacks)
        provider = harness.provider
        with pytest.raises(DspProtocolError) as refusal:
            harness.call(lambda: provider.start_transfer(transfer))
        assert (refusal.value.status_code, refusal.value.code) == (400, "invalid-agreement")
        assert (refusal.value.provider_pid, refusal.value.consumer_pid) == (transfer, "t1")
        assert len(harness.callbacks) == callbacks
        assert harness.transfer_state(token, transfer) == "REQUESTED"
        fresh = harness.transfer(token, agreement, "t2")
        assert fresh.status_code == 400
        assert _validated_error(fresh)["code"] == ("unsupported-format" if change == "format" else "invalid-agreement")
        assert len(harness.callbacks) == callbacks


@pytest.mark.parametrize("change", ["format", "withdrawn"])
def test_a_consumer_resume_is_refused_for_a_dataset_no_longer_served_in_its_format(change: str) -> None:
    with Harness() as harness:
        token = harness.token()
        _pid, agreement = harness.finalize(token)
        started = harness.transfer(token, agreement)
        assert started.status_code == 201, started.text
        transfer = started.json()["providerPid"]
        assert harness.transfer_state(token, transfer) == "STARTED"
        provider = harness.provider
        harness.call(lambda: provider.suspend_transfer(transfer))
        harness.republish(*((_csv_one(), TWO) if change == "format" else (TWO,)))
        callbacks = len(harness.callbacks)
        path = f"/dsp/2025-1/transfers/{transfer}/start"
        resume = _message("TransferStartMessage", providerPid=transfer, consumerPid="t1")
        refused = harness.client.post(path, json=resume, headers=_bearer(token))
        assert refused.status_code == 400, refused.text
        document = _validated_error(refused)
        assert document["code"] == "invalid-agreement"
        assert (document["providerPid"], document["consumerPid"]) == (transfer, "t1")
        assert refused.headers["cache-control"] == "no-store"
        assert harness.transfer_state(token, transfer) == "SUSPENDED"
        harness.drain()
        assert len(harness.callbacks) == callbacks
        harness.republish(ONE, TWO)
        resumed = harness.client.post(path, json=resume, headers=_bearer(token))
        assert resumed.status_code == 200, resumed.text
        assert harness.transfer_state(token, transfer) == "STARTED"
        # In a state that admits no resume, the state error comes first whatever the catalogue holds.
        harness.republish(TWO)
        again = harness.client.post(path, json=resume, headers=_bearer(token))
        assert again.status_code == 400
        assert _validated_error(again)["code"] == "invalid-transition"


def test_identical_transfer_replay_survives_a_catalogue_change() -> None:
    with Harness() as harness:
        token = harness.token()
        _pid, agreement = harness.finalize(token)
        first = harness.transfer(token, agreement)
        assert first.status_code == 201, first.text
        harness.republish(_csv_one(), TWO)
        replay = harness.transfer(token, agreement)
        assert replay.status_code == 201, replay.text
        assert replay.json() == first.json() | {"state": "STARTED"}
        fresh = harness.transfer(token, agreement, "t2")
        assert fresh.status_code == 400
        assert _validated_error(fresh)["code"] == "unsupported-format"
        harness.republish(TWO)
        assert harness.transfer(token, agreement).status_code == 201
        withdrawn = harness.transfer(token, agreement, "t3")
        assert withdrawn.status_code == 400
        assert _validated_error(withdrawn)["code"] == "invalid-agreement"


def test_transfer_agreement_is_resolved_before_the_other_message_checks() -> None:
    with Harness() as harness:
        alice, bob = harness.token(), harness.token()
        _pid, agreement = harness.finalize(alice)
        invalid = _message(
            "TransferRequestMessage",
            consumerPid="t1",
            callbackAddress="http://consumer.example/callback",
            agreementId=agreement,
            format="urn:unsupported",
            dataAddress={"@type": "DataAddress", "endpointType": "https://w3id.org/idsa/v4.1/HTTP"},
        )
        stolen = harness.client.post("/dsp/2025-1/transfers/request", json=invalid, headers=_bearer(bob))
        unknown = harness.client.post(
            "/dsp/2025-1/transfers/request", json={**invalid, "agreementId": MISSING}, headers=_bearer(alice)
        )
        assert stolen.status_code == unknown.status_code == 404
        assert _wire(stolen) == _wire(unknown)
        own = harness.client.post("/dsp/2025-1/transfers/request", json=invalid, headers=_bearer(alice))
        assert own.status_code == 400
        assert _validated_error(own)["code"] == "invalid-callback"


@pytest.mark.parametrize("identifier", ["supplier/1", "supplier\n1", "supplier\x7f1"])
def test_provider_identifiers_must_be_single_path_segments(identifier: str) -> None:
    with Harness() as harness:
        token = harness.token()
        _pid, agreement = harness.finalize(token)
        provider = harness.provider
        provider._uuid_factory = lambda: identifier
        negotiations = dict(provider._state._core._negotiations)
        request: dict[str, object] = {
            **_message("ContractRequestMessage", consumerPid="c2", callbackAddress=CALLBACK, offer=OFFER)
        }
        with pytest.raises(RuntimeError, match="single path segment"):
            harness.call(lambda: provider.request_negotiation(request, consumer=harness.identity(token)))
        transfer: dict[str, object] = {
            **_message(
                "TransferRequestMessage",
                consumerPid="t1",
                callbackAddress=CALLBACK,
                agreementId=agreement,
                format=JSON_FORMAT,
            )
        }
        with pytest.raises(RuntimeError, match="single path segment"):
            harness.call(lambda: provider.request_transfer(transfer, consumer=harness.identity(token)))
        assert provider._state._core._negotiations == negotiations
        assert provider._state._core._transfers == {}
        assert provider._state._core._transfers_by_consumer == {}


@pytest.mark.parametrize("area", ["negotiations", "transfers"])
def test_only_the_exact_creation_paths_skip_the_ownership_check(area: str) -> None:
    """``/request/request`` addresses a provider process called ``request``: the gate answers before the body."""
    with Harness() as harness:
        token = harness.token()
        unknown = harness.client.post(
            f"/dsp/2025-1/{area}/request/request",
            content=b"{}",
            headers={**_bearer(harness.token()), "Content-Type": "application/json"},
        )
        for suffix in ("request/request", "request/start", "request/termination", "request/"):
            response = harness.client.post(
                f"/dsp/2025-1/{area}/{suffix}",
                content=b"{not json",
                headers={**_bearer(token), "Content-Type": "application/json"},
            )
            assert response.status_code == 404, (suffix, response.text)
            document = _validated_error(response)
            assert document["providerPid"] == document["consumerPid"] == ""
            assert response.headers["cache-control"] == "no-store"
            assert _wire(response) == _wire(unknown)
        creation = harness.client.post(
            f"/dsp/2025-1/{area}/request",
            content=b"{not json",
            headers={**_bearer(token), "Content-Type": "application/json"},
        )
        assert creation.status_code == 400


def test_control_characters_in_process_paths_get_the_uniform_404() -> None:
    """A decoded process path ending in a control character never reaches an operation.

    The application is used bare, as Starlette routes a decoded ``/request\n`` to the
    creation operation, while a ``Mount`` in front of it already refuses such a path.
    """
    with Harness() as harness:
        token = harness.token()
        pid = harness.negotiate(token)
    with TestClient(harness.dsp_app, base_url=BASE) as client:
        negotiations = len(harness.provider._state._core._negotiations)
        request = _message("ContractRequestMessage", consumerPid="c9", callbackAddress=CALLBACK, offer=OFFER)
        checks = [
            ("GET", f"/2025-1/negotiations/{pid}%0A", None, "ContractNegotiationError"),
            ("POST", "/2025-1/negotiations/request%0A", request, "ContractNegotiationError"),
            ("POST", "/2025-1/transfers/request%0A", None, "TransferError"),
            ("GET", f"/2025-1/transfers/{pid}%7F", None, "TransferError"),
        ]
        for method, path, body, type_name in checks:
            response = client.request(method, path, json=body, headers=_bearer(token))
            assert response.status_code == 404, (path, response.text)
            document = _validated_error(response)
            assert document["@type"] == type_name
            assert document["code"] == "not-found"
            assert document["consumerPid"] == ""
            assert response.headers["cache-control"] == "no-store"
        assert len(harness.provider._state._core._negotiations) == negotiations


@dataclass(frozen=True)
class _Misbehaving:
    """An authenticator that answers with fixed, possibly malformed, values."""

    identity: object = None
    answer: object = None

    @property
    def auth(self) -> dict[str, JsonValue]:
        return {"protocol": "urn:example:misbehaving", "version": "1"}

    def authenticate(self, authorization: str) -> object:
        return self.identity

    def challenge(self, authorizations: object) -> object:
        return self.answer


def _internal_errors(authenticator: _Misbehaving) -> None:
    """Every negotiation request answers the JSON 500 without a challenge, and nothing is created.

    The authenticator is fixed at construction, so the misbehaving one gets its own
    provider, seeded with one negotiation through the Python API.
    """
    provider = DspProvider(
        config(dsp_mount="/dsp"),
        publications=(DspPublicationRecord(dataset=ONE), DspPublicationRecord(dataset=TWO)),
        authenticator=authenticator,  # type: ignore[arg-type]  # deliberately malformed
        state=SingleProcessMemoryStateHandler(),
        automatic_progression=False,
    )
    request: dict[str, object] = {
        **_message("ContractRequestMessage", consumerPid="c1", callbackAddress=CALLBACK, offer=OFFER)
    }
    created = asyncio.run(provider.request_negotiation(request, consumer="urn:uuid:party"))
    pid = str(created["providerPid"])
    app = compose_asgi_apps([ASGIAppMount("/dsp", create_dsp_app(provider))])
    with TestClient(app, base_url=BASE, raise_server_exceptions=False) as client:
        responses = [
            client.get(f"/dsp/2025-1/negotiations/{pid}", headers=_bearer("token")),
            client.post(
                "/dsp/2025-1/negotiations/request",
                json=_message("ContractRequestMessage", consumerPid="c9", callbackAddress=CALLBACK, offer=OFFER),
                headers=_bearer("token"),
            ),
        ]
    for response in responses:
        assert response.status_code == 500, response.text
        assert "www-authenticate" not in response.headers
        # The body reveals nothing of the request, not even the route's provider process segment.
        assert _validated_error(response) == _internal_error("ContractNegotiationError", process=True)
        assert response.headers["cache-control"] == "no-store"
    assert list(provider._state._core._negotiations) == [pid]


@pytest.mark.parametrize(
    "identity",
    [
        SessionIdentity("", START + timedelta(days=1)),
        SessionIdentity("urn:uuid:party", START.replace(tzinfo=None)),
        SessionIdentity("urn:uuid:party", "2026-12-02T00:00:00Z"),  # type: ignore[arg-type]
        SimpleNamespace(party="urn:uuid:party"),
        "urn:uuid:party",
        object(),
    ],
)
def test_a_malformed_party_from_the_authenticator_is_an_internal_error(identity: object) -> None:
    _internal_errors(_Misbehaving(identity=identity))


@pytest.mark.parametrize(
    "answer",
    [
        SimpleNamespace(status_code=403, www_authenticate="Bearer", code="c", reason="r"),
        SimpleNamespace(status_code=200, www_authenticate="Bearer", code="c", reason="r"),
        SimpleNamespace(status_code=401.0, www_authenticate="Bearer", code="c", reason="r"),
        SimpleNamespace(status_code=True, www_authenticate="Bearer", code="c", reason="r"),
        SimpleNamespace(status_code=401, www_authenticate="Bearer", code="c", reason="\ud800"),
        SimpleNamespace(status_code=401, www_authenticate="Bearer\r\nSet-Cookie: x=y", code="c", reason="r"),
        SimpleNamespace(status_code=401, www_authenticate="Bearer realm=\"é\"", code="c", reason="r"),
        SimpleNamespace(status_code=401, www_authenticate="", code="c", reason="r"),
        SimpleNamespace(status_code=401, www_authenticate=b"Bearer", code="c", reason="r"),
        SimpleNamespace(status_code=401, www_authenticate="Bearer", code="", reason="r"),
        SimpleNamespace(status_code=401, www_authenticate="Bearer", code="c", reason=None),
        SimpleNamespace(status_code=401, www_authenticate="Bearer", code="c"),
        None,
    ],
)
def test_a_malformed_challenge_from_the_authenticator_is_an_internal_error(answer: object) -> None:
    _internal_errors(_Misbehaving(answer=answer))


@pytest.mark.parametrize("method", ["HEAD", "PUT", "DELETE", "OPTIONS", "PATCH"])
def test_other_methods_on_a_foreign_process_get_the_uniform_404(method: str) -> None:
    with Harness() as harness, Harness() as empty:
        owner, foreign = harness.token(), harness.token()
        pid = harness.negotiate(owner)
        for path, allowed in (
            (f"/dsp/2025-1/negotiations/{pid}", {"GET", "HEAD"}),
            (f"/dsp/2025-1/negotiations/{pid}/events", {"POST"}),
        ):
            refused = harness.client.request(method, path, headers=_bearer(foreign))
            unknown = empty.client.request(method, path, headers=_bearer(foreign))
            assert refused.status_code == 404
            assert _wire(refused) == _wire(unknown)
            assert "allow" not in refused.headers
            if method != "HEAD":
                document = _validated_error(refused)
                assert (document["providerPid"], document["consumerPid"]) == ("", "")
            owned = harness.client.request(method, path, headers=_bearer(owner))
            if method == "HEAD" and "HEAD" in allowed:
                assert owned.status_code == 200
                continue
            assert owned.status_code == 405
            if method != "HEAD":
                # The owner's 405 carries its own process's stored identifiers.
                document = _validated_error(owned)
                assert (document["providerPid"], document["consumerPid"]) == (pid, "c1")
            assert {item.strip() for item in owned.headers["allow"].split(",")} == allowed
            assert owned.headers["cache-control"] == "no-store"


def test_successful_negotiation_and_transfer_responses_are_not_stored() -> None:
    with Harness() as harness:
        token = harness.token()
        pid = harness.negotiate(token)
        state = harness.client.get(f"/dsp/2025-1/negotiations/{pid}", headers=_bearer(token))
        assert state.status_code == 200
        assert state.headers["cache-control"] == "no-store"
        verified = harness.client.post(
            f"/dsp/2025-1/negotiations/{pid}/agreement/verification",
            json=_message("ContractAgreementVerificationMessage", providerPid=pid, consumerPid="c1"),
            headers=_bearer(token),
        )
        assert verified.status_code == 200
        assert verified.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("source", ["withdrawn", "empty"])
def test_an_agreement_for_a_withdrawn_dataset_terminates_the_negotiation(
    source: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The dataset left the catalogue, possibly as its last dataset (an empty publication source)."""
    with Harness() as harness:
        token = harness.token()
        pid = harness.negotiate(token, automatic=False)
        second = harness.negotiate(token, "c2", automatic=False)
        harness.republish(*((TWO,) if source == "withdrawn" else ()))
        provider = harness.provider
        with pytest.raises(DspProtocolError) as refusal:
            harness.call(lambda: provider.send_agreement(pid))
        assert (refusal.value.status_code, refusal.value.code) == (400, "invalid-offer")
        assert (refusal.value.provider_pid, refusal.value.consumer_pid) == (pid, "c1")
        assert harness.negotiation_state(token, pid) == "TERMINATED"
        termination = harness.callbacks[-1][1]
        assert termination["@type"] == "ContractNegotiationTerminationMessage"
        assert termination["code"] == "invalid-offer"
        # As an automatic callback, the refusal is a logged protocol failure, not an unexpected one.
        with caplog.at_level(logging.WARNING, logger="httk.serve.dsp.provider"):
            harness.call(lambda: provider._run_automatic(provider.send_agreement(second)))
        assert "automatic DSP callback failed" in caplog.text
        assert "unexpected" not in caplog.text
        assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []
        assert harness.negotiation_state(token, second) == "TERMINATED"
        # In a state that admits no agreement, the state error comes first and nothing is terminated.
        with pytest.raises(DspProtocolError) as wrong_state:
            harness.call(lambda: provider.send_agreement(second))
        assert wrong_state.value.code == "invalid-transition"


@pytest.mark.parametrize("source", ["withdrawn", "empty", "invalid"])
def test_a_wrong_state_verification_is_an_invalid_transition_whatever_the_catalogue(source: str) -> None:
    with Harness() as harness:
        token = harness.token()
        pid = harness.negotiate(token, automatic=False)
        harness.republish(*{"withdrawn": (TWO,), "empty": (), "invalid": (ONE, ONE)}[source])
        response = harness.client.post(
            f"/dsp/2025-1/negotiations/{pid}/agreement/verification",
            json=_message("ContractAgreementVerificationMessage", providerPid=pid, consumerPid="c1"),
            headers=_bearer(token),
        )
        assert response.status_code == 400, response.text
        assert _validated_error(response)["code"] == "invalid-transition"
        assert harness.negotiation_state(token, pid) == "REQUESTED"


def test_session_endpoint_and_gate_are_route_relative_under_a_root_path() -> None:
    harness = Harness()

    async def mounted(scope: Scope, receive: Receive, send: Send) -> None:
        # As behind a server root path or a mount, the prefix is in both root_path and path.
        if scope["type"] == "http":
            scope = {**scope, "root_path": "/api", "path": "/api" + scope["path"]}
        await harness.app(scope, receive, send)

    with TestClient(mounted, base_url=BASE, follow_redirects=False) as client:
        issued = client.post("/dsp/session")
        assert issued.status_code == 200, issued.text
        assert issued.headers["cache-control"] == "no-store"
        token = issued.json()["access_token"]
        assert harness.sessions.authenticate(f"Bearer {token}") is not None
        for path in ("/dsp/session/", "/dsp/session%0A", "/dsp/2025-1/session"):
            assert client.post(path).status_code == 404, path
            assert "access_token" not in client.post(path).text
        gated = client.get(f"/dsp/2025-1/negotiations/{MISSING}", headers=_bearer(token))
        assert gated.status_code == 404
        assert gated.headers["cache-control"] == "no-store"
        assert _validated_error(gated)["providerPid"] == ""
        challenged = client.get(f"/dsp/2025-1/negotiations/{MISSING}")
        assert challenged.status_code == 401
        assert challenged.headers["www-authenticate"] == _REALM
