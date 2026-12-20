"""Provider modes, party binding in the Python API, delivery cancellation and extra endpoints."""

import asyncio
from datetime import UTC, datetime

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from test_dsp_config import PartyAuthenticator, as_party, config, party, publication

from httk.serve.dsp import (
    DSP_2025_1_SPECIFICATION,
    DSP_CONTEXT,
    DSP_VERSION,
    DspProtocolError,
    DspProvider,
    DspPublicationRecord,
    JsonValue,
    SingleProcessMemoryStateHandler,
    create_dsp_app,
)
from httk.serve.dsp.validation import dsp_contract

ALICE, BOB = party("alice"), party("bob")
ONE = publication("one")
CALLBACK = "https://consumer.example/callback"
OFFER: dict[str, JsonValue] = {
    "@id": ONE.offer_id,
    "@type": "Offer",
    "target": ONE.dataset.id,
    "permission": [{"action": "use"}],
}
EXPIRY = datetime(2026, 12, 2, tzinfo=UTC)


def _message(type_name: str, **members: JsonValue) -> dict[str, object]:
    return {"@context": [DSP_CONTEXT], "@type": type_name, **members}


def _negotiation_request(consumer_pid: str = "c1") -> dict[str, object]:
    return _message("ContractRequestMessage", consumerPid=consumer_pid, callbackAddress=CALLBACK, offer=OFFER)


def _transfer_request(agreement: str, consumer_pid: str = "t1", callback: str = CALLBACK) -> dict[str, object]:
    return _message(
        "TransferRequestMessage",
        consumerPid=consumer_pid,
        callbackAddress=callback,
        agreementId=agreement,
        format=ONE.file_format,
    )


class Recorder:
    """Callback sender recording every delivery; ``hold`` makes deliveries wait until released."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.hold: asyncio.Event | None = None
        self.entered = asyncio.Event()

    async def __call__(self, url: str, document: dict[str, object]) -> int:
        self.calls.append((url, document))
        if self.hold is not None:
            self.entered.set()
            await self.hold.wait()
        return 204


def _provider(sender: Recorder | None = None, **changes: object) -> DspProvider:
    values: dict[str, object] = {
        "publications": (DspPublicationRecord(dataset=ONE),),
        "authenticator": PartyAuthenticator(),
        "state": SingleProcessMemoryStateHandler(),
        "automatic_progression": False,
        "callback_sender": sender or Recorder(),
    }
    values.update(changes)
    return DspProvider(config(), **values)  # type: ignore[arg-type]


async def _finalized(provider: DspProvider, consumer: str, consumer_pid: str = "c1") -> tuple[str, str]:
    """Drive one negotiation to FINALIZED through the Python API; return its process and agreement IDs."""
    created = await provider.request_negotiation(_negotiation_request(consumer_pid), consumer=consumer)
    pid = str(created["providerPid"])
    await provider.send_agreement(pid)
    await provider.verify_agreement(
        pid,
        _message("ContractAgreementVerificationMessage", providerPid=pid, consumerPid=consumer_pid),
        consumer=consumer,
    )
    await provider.finalize_negotiation(pid)
    record = await provider._state.negotiation(pid)
    assert record.agreement is not None
    return pid, record.agreement.id


def test_the_agreement_assignee_is_the_authenticated_party_not_the_consumer_pid() -> None:
    async def exercise() -> None:
        sender = Recorder()
        provider = _provider(sender)
        created = await provider.request_negotiation(_negotiation_request(), consumer=ALICE, consumer_expires_at=EXPIRY)
        pid = str(created["providerPid"])
        record = await provider._state.negotiation(pid)
        assert (record.consumer, record.consumer_expires_at) == (ALICE, EXPIRY)
        await provider.send_agreement(pid)
        agreement = sender.calls[-1][1]["agreement"]
        assert isinstance(agreement, dict)
        assert agreement["assignee"] == ALICE
        assert agreement["assigner"] == provider.config.participant_id
        stored = (await provider._state.negotiation(pid)).agreement
        assert stored is not None and stored.assignee == ALICE
        assert await provider.owns("negotiation", pid, ALICE)
        assert not await provider.owns("negotiation", pid, BOB)
        assert not await provider.owns("transfer", pid, ALICE)

    asyncio.run(exercise())


def test_transfers_need_the_negotiating_party_and_are_idempotent_per_party() -> None:
    async def exercise() -> None:
        provider = _provider()
        _pid, alices = await _finalized(provider, ALICE)
        _other, bobs = await _finalized(provider, BOB, "c1")
        with pytest.raises(DspProtocolError) as foreign:
            await provider.request_transfer(_transfer_request(alices), consumer=BOB)
        with pytest.raises(DspProtocolError) as unknown:
            await provider.request_transfer(_transfer_request("urn:uuid:unknown"), consumer=BOB)
        assert foreign.value.status_code == unknown.value.status_code == 404
        assert foreign.value.as_document() == unknown.value.as_document()
        first = await provider.request_transfer(_transfer_request(alices), consumer=ALICE, consumer_expires_at=EXPIRY)
        second = await provider.request_transfer(_transfer_request(bobs), consumer=BOB)
        assert first["providerPid"] != second["providerPid"]
        assert await provider.request_transfer(_transfer_request(alices), consumer=ALICE) == first
        record = await provider._state.transfer(str(first["providerPid"]))
        assert (record.consumer, record.consumer_expires_at) == (ALICE, EXPIRY)
        _again, alices_second = await _finalized(provider, ALICE, "c2")
        for conflicting in (
            _transfer_request(alices_second),
            _transfer_request(alices, callback="https://consumer.example/other"),
            {**_transfer_request(alices), "format": "urn:other"},
        ):
            with pytest.raises(DspProtocolError) as duplicate:
                await provider.request_transfer(conflicting, consumer=ALICE)
            assert (duplicate.value.status_code, duplicate.value.code) == (400, "duplicate-process")
        with pytest.raises(DspProtocolError) as foreign_state:
            await provider.get_transfer(str(first["providerPid"]), consumer=BOB)
        assert foreign_state.value.status_code == 404

    asyncio.run(exercise())


@pytest.mark.parametrize("consumer", ["", None, 1])
def test_process_creation_requires_a_party_and_an_aware_expiry(consumer: object) -> None:
    async def exercise() -> None:
        provider = _provider()
        with pytest.raises(TypeError, match="consumer must be"):
            await provider.request_negotiation(_negotiation_request(), consumer=consumer)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="aware datetime"):
            await provider.request_negotiation(
                _negotiation_request(), consumer=ALICE, consumer_expires_at=EXPIRY.replace(tzinfo=None)
            )
        with pytest.raises(TypeError, match="consumer must be"):
            await provider.request_transfer(_transfer_request("a"), consumer=consumer)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="aware datetime"):
            await provider.request_transfer(
                _transfer_request("a"),
                consumer=ALICE,
                consumer_expires_at="2026-12-02T00:00:00Z",  # type: ignore[arg-type]
            )
        assert provider._state._core._negotiations == {}
        assert provider._state._core._transfers == {}

    asyncio.run(exercise())


def test_automatic_progression_is_a_mutable_provider_attribute() -> None:
    async def exercise() -> None:
        sender = Recorder()
        provider = _provider(sender, automatic_progression=True)
        assert provider.automatic_progression is True
        await provider.request_negotiation(_negotiation_request(), consumer=ALICE)
        await provider.drain_automatic()
        assert [document["@type"] for _url, document in sender.calls] == ["ContractAgreementMessage"]
        provider.automatic_progression = False
        await provider.request_negotiation(_negotiation_request("c2"), consumer=ALICE)
        await provider.drain_automatic()
        assert len(sender.calls) == 1

    asyncio.run(exercise())
    with pytest.raises(TypeError, match="automatic_progression"):
        _provider(automatic_progression=1)


@pytest.mark.parametrize(
    "authenticator",
    [object(), {"auth": {}}, type("NoChallenge", (), {"auth": {}, "authenticate": lambda self, a: None})()],
)
def test_the_authenticator_must_provide_the_interface(authenticator: object) -> None:
    with pytest.raises(TypeError, match="authenticator must provide"):
        _provider(authenticator=authenticator)


@pytest.mark.parametrize("kind", ["negotiation", "transfer"])
def test_a_cancelled_delivery_releases_its_reservation(kind: str) -> None:
    """A delivery cancelled mid-flight (for example at shutdown) is recorded as failed and out of sync."""

    async def exercise() -> None:
        sender = Recorder()
        provider = _provider(sender)
        if kind == "negotiation":
            created = await provider.request_negotiation(_negotiation_request(), consumer=ALICE)
            pid = str(created["providerPid"])
            action = provider.send_offer(pid)
        else:
            _negotiation, agreement = await _finalized(provider, ALICE)
            created = await provider.request_transfer(_transfer_request(agreement), consumer=ALICE)
            pid = str(created["providerPid"])
            action = provider.start_transfer(pid)
        sender.hold = asyncio.Event()
        task = asyncio.create_task(action)
        await sender.entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        state = provider._state
        record = await (state.negotiation(pid) if kind == "negotiation" else state.transfer(pid))
        assert record.pending_transition is None
        assert record.delivery.out_of_sync
        assert record.delivery.last_error == "callback delivery was cancelled"
        assert record.state == "REQUESTED"
        # Only a termination is accepted now, and it still goes through.
        sender.hold = None
        if kind == "negotiation":
            await provider.terminate_negotiation(pid)
            assert (await provider.get_negotiation(pid, consumer=ALICE))["state"] == "TERMINATED"
        else:
            await provider.terminate_transfer(pid)
            assert (await provider.get_transfer(pid, consumer=ALICE))["state"] == "TERMINATED"

    asyncio.run(exercise())


def _catalogue_only() -> DspProvider:
    return DspProvider(config(), publications=(DspPublicationRecord(dataset=ONE),))


def test_a_catalogue_only_provider_serves_discovery_and_the_catalogue_without_the_dsp_claim() -> None:
    provider = _catalogue_only()
    assert provider.authenticator is None
    with pytest.raises(AttributeError):
        provider.authenticator = PartyAuthenticator()  # type: ignore[misc]  # fixed at construction
    with TestClient(create_dsp_app(provider), base_url="https://provider.example") as client:
        discovery = client.get("/.well-known/dspace-version", headers=as_party("alice"))
        catalogue = client.post("/2025-1/catalog/request", json=_message("CatalogRequestMessage"))
        dataset = client.get(f"/2025-1/catalog/datasets/{ONE.dataset.id}")
    assert discovery.status_code == catalogue.status_code == dataset.status_code == 200
    (entry,) = discovery.json()["protocolVersions"]
    assert "auth" not in entry
    (service,) = catalogue.json()["service"]
    standards = [item["@id"] for item in service["dct:conformsTo"]]
    assert standards == [provider.config.dsp_profile]
    assert DSP_2025_1_SPECIFICATION not in catalogue.text
    assert DSP_2025_1_SPECIFICATION not in dataset.text
    assert DSP_2025_1_SPECIFICATION not in str(provider.dcat_catalogue())
    identity_bound = _provider()
    assert DSP_2025_1_SPECIFICATION in str(identity_bound.dsp_dataset(ONE.dataset.id))
    assert identity_bound.version_document()["protocolVersions"][0]["auth"] == PartyAuthenticator().auth  # type: ignore[index, call-overload]


_PROCESS_REQUESTS = [
    ("GET", "/2025-1/negotiations/urn:uuid:x"),
    ("POST", "/2025-1/negotiations/request"),
    ("POST", "/2025-1/negotiations/urn:uuid:x/request"),
    ("POST", "/2025-1/negotiations/urn:uuid:x/events"),
    ("POST", "/2025-1/negotiations/urn:uuid:x/agreement/verification"),
    ("POST", "/2025-1/negotiations/urn:uuid:x/termination"),
    ("GET", "/2025-1/transfers/urn:uuid:x"),
    ("POST", "/2025-1/transfers/request"),
    ("POST", "/2025-1/transfers/urn:uuid:x/start"),
    ("POST", "/2025-1/transfers/urn:uuid:x/suspension"),
    ("POST", "/2025-1/transfers/urn:uuid:x/completion"),
    ("POST", "/2025-1/transfers/urn:uuid:x/termination"),
    ("DELETE", "/2025-1/transfers/urn:uuid:x/unknown"),
    ("POST", "/2025-1/negotiations/request%0A"),
]


@pytest.mark.parametrize(("method", "path"), _PROCESS_REQUESTS)
def test_a_catalogue_only_provider_answers_every_process_path_with_the_dsp_404(method: str, path: str) -> None:
    with TestClient(create_dsp_app(_catalogue_only()), base_url="https://provider.example") as client:
        for headers in ({}, as_party("alice")):
            response = client.request(method, path, json=_negotiation_request(), headers=headers)
            assert response.status_code == 404, response.text
            assert response.headers["content-type"] == "application/json"
            assert response.headers["cache-control"] == "no-store"
            assert "www-authenticate" not in response.headers
            document = response.json()
            schema = "negotiation/contract-negotiation" if "/negotiations/" in path else "transfer/transfer"
            dsp_contract().validate(f"https://w3id.org/dspace/2025/1/{schema}-error-schema.json", document)
            assert (document["code"], document["consumerPid"]) == ("not-found", "")


def test_a_catalogue_only_provider_refuses_every_process_method() -> None:
    async def exercise() -> None:
        provider = _catalogue_only()
        message = _negotiation_request()
        calls = [
            provider.owns("negotiation", "p", ALICE),
            provider.get_negotiation("p", consumer=ALICE),
            provider.request_negotiation(message, consumer=ALICE),
            provider.counter_request("p", message, consumer=ALICE),
            provider.negotiation_event("p", message, consumer=ALICE),
            provider.verify_agreement("p", message, consumer=ALICE),
            provider.receive_negotiation_termination("p", message, consumer=ALICE),
            provider.get_transfer("p", consumer=ALICE),
            provider.request_transfer(message, consumer=ALICE),
            provider.resume_transfer("p", message, consumer=ALICE),
            provider.receive_transfer_suspension("p", message, consumer=ALICE),
            provider.receive_transfer_completion("p", message, consumer=ALICE),
            provider.receive_transfer_termination("p", message, consumer=ALICE),
            provider.send_offer("p"),
            provider.send_agreement("p"),
            provider.finalize_negotiation("p"),
            provider.terminate_negotiation("p"),
            provider.start_transfer("p"),
            provider.suspend_transfer("p"),
            provider.complete_transfer("p"),
            provider.terminate_transfer("p"),
            provider.terminate_expired(),
            provider.sweep_expired(),
        ]
        for call in calls:
            with pytest.raises(RuntimeError, match="require a provider created with an authenticator"):
                await call
        assert provider._state._core._negotiations == {}

    asyncio.run(exercise())


def _endpoint(text: str) -> Starlette:
    async def answer(request: Request) -> PlainTextResponse:
        return PlainTextResponse(f"{text} {request.method}")

    return Starlette(routes=[Route("/{path:path}", answer, methods=["GET", "POST"])])


def test_endpoints_are_served_at_exactly_their_path_ahead_of_the_gate() -> None:
    app = create_dsp_app(_provider(), endpoints={"session": _endpoint("session"), "other": _endpoint("other")})
    with TestClient(app, base_url="https://provider.example") as client:
        assert client.post("/session").text == "session POST"
        assert client.get("/other").text == "other GET"
        for path in ("/session/", "/session%0A", "/session/x", "/2025-1/session", "/sessions"):
            response = client.post(path)
            assert response.status_code == 404, path
            assert "session" not in response.text
        # Everything else is still DSP, gate included.
        assert client.get("/.well-known/dspace-version").status_code == 200
        assert client.get("/2025-1/negotiations/urn:uuid:x").status_code == 401
    mounted = Starlette()
    mounted.mount("/dsp", app)
    with TestClient(mounted, base_url="https://provider.example") as client:
        assert client.post("/dsp/session").text == "session POST"
        assert client.post("/dsp/session/").status_code == 404
        assert client.post("/session").status_code == 404


@pytest.mark.parametrize(
    "key",
    ["", ".", "..", ".well-known", DSP_VERSION, "a/b", "/session", "session/", "a\nb", "a\x00", "a\x7f", "\ud800"],
)
def test_endpoint_keys_must_be_single_free_path_segments(key: str) -> None:
    with pytest.raises(ValueError, match="single path segments"):
        create_dsp_app(_provider(), endpoints={key: _endpoint("x")})


def test_endpoints_must_map_segments_to_serving_applications() -> None:
    with pytest.raises(ValueError, match="single path segments"):
        create_dsp_app(_provider(), endpoints={1: _endpoint("x")})  # type: ignore[dict-item]
    with pytest.raises(TypeError, match="serving applications"):
        create_dsp_app(_provider(), endpoints={"session": lambda scope, receive, send: None})  # type: ignore[dict-item]
    with pytest.raises(TypeError, match="mapping"):
        create_dsp_app(_provider(), endpoints=[("session", _endpoint("x"))])  # type: ignore[arg-type]
