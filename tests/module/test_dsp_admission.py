"""Admission limits (``429``), the bounded round-robin callback scheduler, and retention and eviction of DSP records."""

import asyncio
import gc
import logging
import os
import random
import socket
import threading
import time
import warnings
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_dsp_config import PartyAuthenticator, as_party, config, party
from test_dsp_data_plane import DataHarness
from test_dsp_identity import CALLBACK, OFFER, ONE, _message, _negotiation_request, _transfer_request
from test_dsp_state import SERVICE, assert_claims_held

from httk.serve.dsp import (
    DeliveryStatus,
    DspProtocolError,
    DspProvider,
    DspPublicationRecord,
    JsonValue,
    NegotiationRecord,
    TransferRecord,
    create_dsp_app,
)
from httk.serve.dsp import provider as dsp_provider
from httk.serve.dsp._scheduler import MAX_DEFERRALS, CallbackScheduler, DeferredDelivery, Delivery
from httk.serve.dsp.errors import process_not_found
from httk.serve.dsp.models import AgreementRecord, freeze_json
from httk.serve.dsp.state import DspStateHandler, SingleProcessMemoryStateHandler
from httk.serve.http.webhook import (
    CallbackCapacityError,
    PinnedHttpsJsonPoster,
    WebhookTransportError,
    _ResolvedAddress,
)

ALICE, BOB, CAROL = party("alice"), party("bob"), party("carol")
BASE = "https://provider.example"
NOW = datetime(2026, 12, 10, tzinfo=UTC)
EXPIRY = NOW + timedelta(days=1)
TARPIT = "https://tarpit.example/callback"
FAILING = "https://failing.example/callback"
REASONS = {
    "too-many-processes": "too many processes are retained; retry later",
    "too-many-callbacks": "too many callbacks are pending; retry later",
}


class Clock:
    """Settable provider clock."""

    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


class Tarpit:
    """Callback sender: a delivery to the tarpit host waits until released, others are acknowledged at once.

    ``capacity_errors`` upcoming calls raise :class:`CallbackCapacityError` instead. The failing host
    answers every message but a termination with ``500``.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.waiting: list[asyncio.Event] = []
        self.capacity_errors = 0

    async def __call__(self, url: str, document: dict[str, object]) -> int:
        self.calls.append((url, document))
        if self.capacity_errors:
            self.capacity_errors -= 1
            raise CallbackCapacityError("no delivery slot became free in time")
        if url.startswith(TARPIT):
            event = asyncio.Event()
            self.waiting.append(event)
            await event.wait()
        if url.startswith(FAILING) and "Termination" not in str(document["@type"]):
            return 500
        return 204

    def release_one(self) -> None:
        self.waiting.pop(0).set()

    def release_all(self) -> None:
        for event in self.waiting:
            event.set()
        self.waiting.clear()

    def types(self) -> list[str]:
        return [str(document["@type"]) for _url, document in self.calls]

    def for_process(self, provider_pid: str) -> list[str]:
        return [str(document["@type"]) for _url, document in self.calls if document["providerPid"] == provider_pid]


def _provider(
    sender: object,
    clock: Clock | None = None,
    *,
    automatic: bool = True,
    state: DspStateHandler | None = None,
    **limits: int,
) -> DspProvider:
    values: dict[str, object] = {
        "publications": (DspPublicationRecord(dataset=ONE),),
        "authenticator": PartyAuthenticator(),
        "automatic_progression": automatic,
        "callback_sender": sender,
        "utc_clock": clock or Clock(),
        "limits": limits or None,
        "state": SingleProcessMemoryStateHandler() if state is None else state,
    }
    return DspProvider(config(), **values)  # type: ignore[arg-type]


def _scheduler(provider: DspProvider) -> CallbackScheduler:
    scheduler = provider._callback_scheduler
    assert scheduler is not None
    return scheduler


def _tarpit_request(consumer_pid: str) -> dict[str, object]:
    return _message("ContractRequestMessage", consumerPid=consumer_pid, callbackAddress=TARPIT, offer=OFFER)


async def _until(predicate: Callable[[], bool]) -> None:
    for _round in range(2000):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("the expected state was never reached")


def _wait(predicate: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not predicate():
        assert time.monotonic() < deadline, "the expected state was never reached"
        time.sleep(0.001)


async def _negotiation(
    provider: DspProvider,
    consumer: str = ALICE,
    consumer_pid: str = "n1",
    *,
    expires: datetime | None = None,
    automatic: bool = False,
    tarpit: bool = False,
) -> str:
    """Request a negotiation, with automatic progression only when asked; return its provider process identifier."""
    previous = provider.automatic_progression
    provider.automatic_progression = automatic
    try:
        message = _tarpit_request(consumer_pid) if tarpit else _negotiation_request(consumer_pid)
        created = await provider.request_negotiation(message, consumer=consumer, consumer_expires_at=expires)
    finally:
        provider.automatic_progression = previous
    return str(created["providerPid"])


async def _finalized(
    provider: DspProvider, consumer: str = ALICE, consumer_pid: str = "f1", *, expires: datetime | None = None
) -> tuple[str, str]:
    """Drive a negotiation to FINALIZED without automatic callbacks; return its process and agreement identifiers."""
    pid = await _negotiation(provider, consumer, consumer_pid, expires=expires)
    previous = provider.automatic_progression
    provider.automatic_progression = False
    try:
        await provider.send_agreement(pid)
        await provider.verify_agreement(
            pid,
            _message("ContractAgreementVerificationMessage", providerPid=pid, consumerPid=consumer_pid),
            consumer=consumer,
        )
        await provider.finalize_negotiation(pid)
    finally:
        provider.automatic_progression = previous
    record = await provider._state.negotiation(pid)
    assert record.agreement is not None
    return pid, record.agreement.id


async def _transfer(
    provider: DspProvider,
    agreement: str,
    consumer_pid: str,
    consumer: str = ALICE,
    *,
    expires: datetime | None = None,
    start: bool = False,
) -> str:
    """Request a transfer without automatic callbacks, optionally starting it; return its process identifier."""
    previous = provider.automatic_progression
    provider.automatic_progression = False
    try:
        created = await provider.request_transfer(
            _transfer_request(agreement, consumer_pid), consumer=consumer, consumer_expires_at=expires
        )
        pid = str(created["providerPid"])
        if start:
            await provider.start_transfer(pid)
    finally:
        provider.automatic_progression = previous
    return pid


def _consumer_termination(kind: str, pid: str, consumer_pid: str) -> dict[str, object]:
    type_name = "ContractNegotiationTerminationMessage" if kind == "negotiation" else "TransferTerminationMessage"
    return _message(type_name, providerPid=pid, consumerPid=consumer_pid, code="c", reason=["r"])


def _assert_429(response, kind: str, code: str, pids: tuple[str, str] = ("", "")) -> None:  # type: ignore[no-untyped-def]
    assert response.status_code == 429, response.text
    assert response.headers["retry-after"] == "30"
    assert response.headers["cache-control"] == "no-store"
    document = response.json()
    assert document["@type"] == ("ContractNegotiationError" if kind == "negotiation" else "TransferError")
    assert (document["code"], document["reason"]) == (code, [REASONS[code]])
    assert (document["providerPid"], document["consumerPid"]) == pids


def _assert_refused(error: pytest.ExceptionInfo[DspProtocolError], code: str) -> None:
    assert (error.value.status_code, error.value.code, error.value.detail) == (429, code, REASONS[code])


def _assert_scheduler_idle(scheduler: CallbackScheduler) -> None:
    """Nothing is pending, queued or running, and no bookkeeping entry is left behind."""
    assert (scheduler.total, scheduler.background_total) == (0, 0)
    assert (scheduler._live.by_party, scheduler._background.by_party) == ({}, {})
    assert (scheduler._queues, list(scheduler._ring), scheduler._running) == ({}, [], {})
    assert (scheduler._running_hosts, scheduler._running_background, scheduler._processes) == ({}, 0, {})
    assert scheduler._settling == {}


def _assert_indexes_resolve(state: SingleProcessMemoryStateHandler) -> None:
    """Every index entry resolves to the record it names, and every record is indexed and counted."""
    for (consumer, agreement_id), pid in state._core._agreements.items():
        negotiation = state._core._negotiations[pid]
        assert negotiation.consumer == consumer
        assert negotiation.agreement is not None and negotiation.agreement.id == agreement_id
    for (consumer, consumer_pid), pid in state._core._transfers_by_consumer.items():
        transfer = state._core._transfers[pid]
        assert (transfer.consumer, transfer.consumer_pid) == (consumer, consumer_pid)
    for digest, pid in state._core._data_credentials.items():
        transfer = state._core._transfers[pid]
        assert digest in (transfer.data_credential_sha256, transfer.pending_data_credential_sha256)
    for pid, transfer in state._core._transfers.items():
        assert state._core._transfers_by_consumer[(transfer.consumer, transfer.consumer_pid)] == pid
        for digest in (transfer.data_credential_sha256, transfer.pending_data_credential_sha256):
            assert digest is None or state._core._data_credentials[digest] == pid
    for pid, negotiation in state._core._negotiations.items():
        if negotiation.agreement is not None:
            assert state._core._agreements[(negotiation.consumer, negotiation.agreement.id)] == pid
    records = (*state._core._negotiations.values(), *state._core._transfers.values())
    assert state._core._records_by_party == dict(Counter(record.consumer for record in records))


# Process limits.


def test_a_party_beyond_its_process_limit_is_refused_429_and_nothing_is_stored() -> None:
    provider = _provider(Tarpit(), automatic=False, processes_per_party=3)
    with TestClient(create_dsp_app(provider), base_url=BASE) as client:
        portal = client.portal
        assert portal is not None
        _pid, agreement = portal.call(_finalized, provider)
        alice = as_party("alice")
        first = client.post("/2025-1/transfers/request", json=_transfer_request(agreement, "t1"), headers=alice)
        assert first.status_code == 201, first.text
        second = client.post("/2025-1/transfers/request", json=_transfer_request(agreement, "t2"), headers=alice)
        assert second.status_code == 201, second.text
        # A finalized negotiation and two transfers: the party holds its limit.
        refused = client.post("/2025-1/negotiations/request", json=_negotiation_request("n2"), headers=alice)
        _assert_429(refused, "negotiation", "too-many-processes")
        refused = client.post("/2025-1/transfers/request", json=_transfer_request(agreement, "t3"), headers=alice)
        _assert_429(refused, "transfer", "too-many-processes")
        assert (len(provider._state._core._negotiations), len(provider._state._core._transfers)) == (1, 2)
        # An identical repeated request is no new process and is answered as before.
        replay = client.post("/2025-1/transfers/request", json=_transfer_request(agreement, "t1"), headers=alice)
        assert (replay.status_code, replay.json()) == (201, first.json())
        # A terminal process is retained, and still counts, until it is evicted.
        transfer = first.json()["providerPid"]
        terminated = client.post(
            f"/2025-1/transfers/{transfer}/termination",
            json=_consumer_termination("transfer", transfer, "t1"),
            headers=alice,
        )
        assert terminated.status_code == 200, terminated.text
        refused = client.post("/2025-1/transfers/request", json=_transfer_request(agreement, "t3"), headers=alice)
        _assert_429(refused, "transfer", "too-many-processes")
        # Another party has its own allowance.
        bob = client.post("/2025-1/negotiations/request", json=_negotiation_request("n1"), headers=as_party("bob"))
        assert bob.status_code == 201, bob.text
        _assert_indexes_resolve(provider._state)


def test_the_total_process_limit_refuses_every_party() -> None:
    async def exercise() -> None:
        provider = _provider(Tarpit(), automatic=False, processes=2)
        await _negotiation(provider, ALICE)
        await _negotiation(provider, BOB)
        for consumer in (ALICE, CAROL):
            with pytest.raises(DspProtocolError) as refused:
                await _negotiation(provider, consumer, "n2")
            _assert_refused(refused, "too-many-processes")
        assert len(provider._state._core._negotiations) == 2

    asyncio.run(exercise())


# Pending-callback limits on every request that schedules an automatic callback.


OPERATIONS = ["negotiation_request", "agreement_verification", "transfer_request", "replay_requested", "replay_started"]


@pytest.mark.parametrize("scope", ["party", "total"])
@pytest.mark.parametrize("operation", OPERATIONS)
def test_a_request_whose_callback_cannot_be_admitted_is_refused_429_and_changes_nothing(
    operation: str, scope: str
) -> None:
    tarpit = Tarpit()
    limits = {"pending_callbacks_per_party": 1} if scope == "party" else {"pending_callbacks": 1}
    provider = _provider(tarpit, **limits)
    alice = as_party("alice")
    with TestClient(create_dsp_app(provider), base_url=BASE) as client:
        portal = client.portal
        assert portal is not None

        async def prepare() -> tuple[str, str, str]:
            """Return the request path, its body's agreement or process, and the process it addresses."""
            if operation == "agreement_verification":
                pid = await _negotiation(provider, ALICE, "n1")
                previous, provider.automatic_progression = provider.automatic_progression, False
                await provider.send_agreement(pid)
                provider.automatic_progression = previous
                return f"/2025-1/negotiations/{pid}/agreement/verification", "", pid
            if operation == "negotiation_request":
                return "/2025-1/negotiations/request", "", ""
            _pid, agreement = await _finalized(provider)
            if operation == "transfer_request":
                return "/2025-1/transfers/request", agreement, ""
            transfer = await _transfer(provider, agreement, "t1", start=operation == "replay_started")
            return "/2025-1/transfers/request", agreement, transfer

        path, agreement, process = portal.call(prepare)

        def body() -> dict[str, object]:
            if operation == "negotiation_request":
                return _negotiation_request("n2")
            if operation == "agreement_verification":
                return _message("ContractAgreementVerificationMessage", providerPid=process, consumerPid="n1")
            return _transfer_request(agreement, "t1")

        def snapshot() -> tuple[object, ...]:
            state = provider._state
            return (
                tuple(state._core._negotiations.values()),
                tuple(state._core._transfers.values()),
                dict(state._core._data_credentials),
                len(tarpit.calls),
            )

        # Another delivery, stuck at a tarpit, holds the only admission there is.
        occupant = ALICE if scope == "party" else BOB

        async def occupy() -> None:
            await _negotiation(provider, occupant, "occupant", automatic=True, tarpit=True)
            await _until(lambda: len(tarpit.waiting) == 1)

        portal.call(occupy)
        before = snapshot()
        refused = client.post(path, json=body(), headers=alice)
        kind = "negotiation" if operation in ("negotiation_request", "agreement_verification") else "transfer"
        own = (process, "n1") if operation == "agreement_verification" else ("", "")
        _assert_429(refused, kind, "too-many-callbacks", own)
        assert snapshot() == before
        assert _scheduler(provider).total == 1

        portal.call(tarpit.release_all)
        portal.call(provider.drain_automatic)
        assert _scheduler(provider).total == 0
        sent = len(tarpit.calls)
        accepted = client.post(path, json=body(), headers=alice)
        assert accepted.status_code in (200, 201), accepted.text
        portal.call(provider.drain_automatic)
        expected = {
            "negotiation_request": "ContractAgreementMessage",
            "agreement_verification": "ContractNegotiationEventMessage",
        }.get(operation, "TransferStartMessage")
        assert tarpit.types()[sent:] == [expected]
        assert _scheduler(provider).total == 0
        _assert_indexes_resolve(provider._state)


@pytest.mark.parametrize("started", [False, True])
def test_a_replay_whose_start_is_still_queued_schedules_no_second_start(started: bool) -> None:
    async def exercise() -> None:
        tarpit = Tarpit()
        provider = _provider(tarpit, callback_concurrency=1, pending_callbacks_per_party=1)
        _pid, agreement = await _finalized(provider)
        if started:
            transfer = await _transfer(provider, agreement, "t1", start=True)
        await _negotiation(provider, CAROL, "hold", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        first = await provider.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)
        if not started:
            transfer = str(first["providerPid"])
        scheduler = _scheduler(provider)
        assert (scheduler.pending(ALICE), ("transfer", transfer) in scheduler.processes()) == (1, True)
        # ALICE holds its only admission; the replay needs none, and is answered as before.
        assert await provider.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE) == first
        assert (scheduler.pending(ALICE), scheduler.total) == (1, 2)
        tarpit.release_all()
        await provider.drain_automatic()
        assert tarpit.for_process(transfer).count("TransferStartMessage") == (2 if started else 1)
        assert provider._state._core._transfers[transfer].state == "STARTED"
        _assert_scheduler_idle(scheduler)

    asyncio.run(exercise())


def test_a_start_held_for_its_response_is_busy_until_it_settles_or_is_given_back() -> None:
    async def exercise() -> None:
        tarpit = Tarpit()
        provider = _provider(tarpit)
        _pid, agreement = await _finalized(provider)
        batch = provider.automatic_batch()
        first = await provider.request_transfer(
            _transfer_request(agreement, "t1"), consumer=ALICE, _automatic_batch=batch
        )
        transfer = str(first["providerPid"])
        scheduler = _scheduler(provider)
        assert (("transfer", transfer) in scheduler.processes(), scheduler.pending(ALICE)) == (True, 1)
        # A replay before the response's hook released the start schedules nothing more.
        assert await provider.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE) == first
        assert scheduler.pending(ALICE) == 1
        await provider.release_automatic(batch)
        await provider.drain_automatic()
        assert tarpit.for_process(transfer) == ["TransferStartMessage"]
        _assert_scheduler_idle(scheduler)
        # A held start that is given back leaves the process idle again.
        batch = provider.automatic_batch()
        second = await provider.request_transfer(
            _transfer_request(agreement, "t2"), consumer=ALICE, _automatic_batch=batch
        )
        assert ("transfer", str(second["providerPid"])) in scheduler.processes()
        provider._discard_automatic(batch)
        assert ("transfer", str(second["providerPid"])) not in scheduler.processes()
        await provider.drain_automatic()
        _assert_scheduler_idle(scheduler)
        assert_claims_held(provider._state, provider, settled=True)

    asyncio.run(exercise())


@pytest.mark.parametrize("stage", ["reserve", "delivery", "commit"])
@pytest.mark.parametrize("kind", ["negotiation", "transfer"])
def test_a_send_cancelled_after_its_reservation_leaves_no_pending_reservation(kind: str, stage: str) -> None:
    """A send cancelled while its reservation, delivery or commit is outstanding settles the reservation by its token.

    A reservation whose answer never arrived is released (nothing was sent); a
    delivery cancelled midway, or an acknowledgement whose commit never
    happened, is recorded as failed.
    """

    async def exercise() -> None:
        tarpit = Tarpit()
        provider = _provider(tarpit, automatic=False)
        if kind == "negotiation":
            pid = await _negotiation(provider)
            send = provider.send_agreement(pid)
        else:
            _negotiation_pid, agreement = await _finalized(provider)
            pid = await _transfer(provider, agreement, "t1")
            send = provider.start_transfer(pid)
        state = provider._state
        reached = asyncio.Event()

        def outstanding(name: str, *, happened: bool) -> None:
            """Make one state call hang, before or after it took effect, until it is cancelled."""
            call = getattr(state, name)

            async def hang(*args: object, **kwargs: object) -> object:
                result = await call(*args, **kwargs) if happened else None
                reached.set()
                await asyncio.Event().wait()
                return result

            setattr(state, name, hang)

        if stage == "reserve":
            outstanding(f"reserve_{kind}", happened=True)
        elif stage == "commit":
            outstanding(f"commit_{kind}", happened=False)
        else:

            async def hold(_url: str, _document: dict[str, object]) -> int:
                reached.set()
                await asyncio.Event().wait()
                return 204

            provider._sender = hold
        task = asyncio.create_task(send)
        await reached.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        record: NegotiationRecord | TransferRecord = (
            state._core._negotiations[pid] if kind == "negotiation" else state._core._transfers[pid]
        )
        assert (record.state, record.pending_transition) == ("REQUESTED", None)
        assert record.delivery.out_of_sync is (stage != "reserve")
        assert (
            record.delivery.last_error
            == {
                "reserve": None,
                "delivery": "callback delivery was cancelled",
                "commit": "acknowledged callback was not recorded: CancelledError",
            }[stage]
        )
        assert state._core._data_credentials == {}
        assert_claims_held(state, provider, settled=True)

    asyncio.run(exercise())


def test_a_request_refused_after_its_admission_gives_the_admission_back() -> None:
    """The callback admission taken before storing is withdrawn on a process-limit refusal or an identifier clash."""

    async def exercise() -> None:
        tarpit = Tarpit()
        provider = _provider(tarpit, processes_per_party=4)
        forced: list[str] = []
        provider._uuid_factory = lambda: forced.pop(0) if forced else uuid4()
        scheduler = provider._scheduler()
        _pid, agreement = await _finalized(provider)
        first = await provider.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)
        negotiation = await _negotiation(provider, consumer_pid="n2", automatic=True)
        await provider.drain_automatic()
        _assert_scheduler_idle(scheduler)
        # The same provider process identifiers again: each clash is refused and admits nothing.
        forced.append(negotiation.removeprefix("urn:uuid:"))
        with pytest.raises(DspProtocolError) as refused:
            await _negotiation(provider, consumer_pid="n3", automatic=True)
        assert (refused.value.status_code, refused.value.code) == (400, "duplicate-process")
        assert scheduler.total == 0
        forced.append(str(first["providerPid"]).removeprefix("urn:uuid:"))
        with pytest.raises(DspProtocolError) as refused:
            await provider.request_transfer(_transfer_request(agreement, "t2"), consumer=ALICE)
        assert (refused.value.status_code, refused.value.code) == (400, "duplicate-process")
        assert scheduler.total == 0
        # ALICE now holds its limit of four processes.
        await _negotiation(provider, consumer_pid="n4")
        with pytest.raises(DspProtocolError) as refused:
            await _negotiation(provider, consumer_pid="n5", automatic=True)
        _assert_refused(refused, "too-many-processes")
        with pytest.raises(DspProtocolError) as refused:
            await provider.request_transfer(_transfer_request(agreement, "t3"), consumer=ALICE)
        _assert_refused(refused, "too-many-processes")
        _assert_scheduler_idle(scheduler)
        _assert_indexes_resolve(provider._state)

    asyncio.run(exercise())


@pytest.mark.parametrize("started", [False, True])
def test_a_transfer_found_existing_only_when_stored_gives_its_admission_back(started: bool) -> None:
    """A request racing an identical one finds the transfer at the store: it is answered as a repeated request."""

    async def exercise() -> None:
        tarpit = Tarpit()
        provider = _provider(tarpit)
        _pid, agreement = await _finalized(provider)
        transfer = await _transfer(provider, agreement, "t1", start=started)
        state = provider._state
        lookup = state.transfer_for_consumer
        reserve = state.reserve_transfer
        transitions: list[object] = []

        async def recorded(provider_pid: str, **kwargs: object) -> tuple[TransferRecord, str]:
            transitions.append(kwargs["transition"])
            return await reserve(provider_pid, **kwargs)  # type: ignore[arg-type]

        state.reserve_transfer = recorded  # type: ignore[method-assign]

        async def missed(consumer: str, consumer_pid: str) -> TransferRecord | None:
            state.transfer_for_consumer = lookup  # type: ignore[method-assign]
            return None

        state.transfer_for_consumer = missed  # type: ignore[method-assign]
        replay = await provider.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)
        assert replay["providerPid"] == transfer
        assert set(state._core._transfers) == {transfer}
        scheduler = _scheduler(provider)
        # Only the start the repeated request schedules is pending; the first admission was given back.
        assert scheduler.pending(ALICE) == 1
        await provider.drain_automatic()
        # Exactly the repeated request's callback: a start, or for a started transfer a repeated start.
        assert transitions == (["repeat-start"] if started else ["start"])
        assert tarpit.for_process(transfer) == ["TransferStartMessage"] * (2 if started else 1)
        assert state._core._transfers[transfer].state == "STARTED"
        _assert_scheduler_idle(scheduler)

    asyncio.run(exercise())


def test_a_verification_whose_receive_fails_gives_its_admission_back() -> None:
    async def exercise() -> None:
        provider = _provider(Tarpit())
        pid = await _negotiation(provider)
        provider.automatic_progression = False
        await provider.send_agreement(pid)
        provider.automatic_progression = True
        scheduler = provider._scheduler()
        state = provider._state

        async def lost(*_args: object, **_kwargs: object) -> NegotiationRecord:
            assert scheduler.pending(ALICE) == 1  # the admission was taken before the state call
            raise RuntimeError("the state call failed")

        state.receive_negotiation = lost  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="the state call failed"):
            await provider.verify_agreement(
                pid, _message("ContractAgreementVerificationMessage", providerPid=pid, consumerPid="n1"), consumer=ALICE
            )
        _assert_scheduler_idle(scheduler)
        assert state._core._negotiations[pid].state == "AGREED"

    asyncio.run(exercise())


def test_a_party_over_both_the_callback_and_the_process_limit_is_refused_too_many_callbacks() -> None:
    """The callback admission is taken before the process is stored, so its refusal comes first (accepted change)."""

    async def exercise() -> None:
        tarpit = Tarpit()
        provider = _provider(tarpit, processes_per_party=1, pending_callbacks_per_party=1)
        await _negotiation(provider, ALICE, "n1", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        with pytest.raises(DspProtocolError) as refused:
            await _negotiation(provider, ALICE, "n2", automatic=True)
        _assert_refused(refused, "too-many-callbacks")
        assert len(provider._state._core._negotiations) == 1
        tarpit.release_all()
        await provider.drain_automatic()
        with pytest.raises(DspProtocolError) as refused:
            await _negotiation(provider, ALICE, "n2", automatic=True)
        _assert_refused(refused, "too-many-processes")
        _assert_scheduler_idle(_scheduler(provider))

    asyncio.run(exercise())


def test_a_verification_in_a_wrong_state_is_an_invalid_transition_whatever_the_catalogue_holds() -> None:
    async def exercise() -> None:
        provider = _provider(Tarpit())
        verified = await _negotiation(provider, consumer_pid="n1")
        agreed = await _negotiation(provider, consumer_pid="n2")
        provider.automatic_progression = False
        for pid in (verified, agreed):
            await provider.send_agreement(pid)
        await provider.verify_agreement(
            verified,
            _message("ContractAgreementVerificationMessage", providerPid=verified, consumerPid="n1"),
            consumer=ALICE,
        )
        provider.automatic_progression = True
        provider._inline_publications = ()  # the agreements' dataset is withdrawn
        scheduler = provider._scheduler()
        with pytest.raises(DspProtocolError) as refused:
            await provider.verify_agreement(
                verified,
                _message("ContractAgreementVerificationMessage", providerPid=verified, consumerPid="n1"),
                consumer=ALICE,
            )
        assert (refused.value.status_code, refused.value.code) == (400, "invalid-transition")
        with pytest.raises(DspProtocolError) as refused:
            await provider.verify_agreement(
                agreed,
                _message("ContractAgreementVerificationMessage", providerPid=agreed, consumerPid="n2"),
                consumer=ALICE,
            )
        assert (refused.value.status_code, refused.value.code) == (400, "invalid-agreement")
        assert (await provider._state.negotiation(agreed)).state == "AGREED"
        _assert_scheduler_idle(scheduler)

    asyncio.run(exercise())


def test_a_repeated_start_finding_no_capacity_is_queued_again() -> None:
    async def exercise() -> None:
        tarpit = Tarpit()
        provider = _provider(tarpit)
        _pid, agreement = await _finalized(provider)
        transfer = await _transfer(provider, agreement, "t1", start=True)
        tarpit.capacity_errors = 1
        await provider.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)
        await provider.drain_automatic()
        assert tarpit.for_process(transfer) == ["TransferStartMessage"] * 3
        record = provider._state._core._transfers[transfer]
        assert (record.state, record.pending_transition, record.delivery) == ("STARTED", None, DeliveryStatus())
        _assert_scheduler_idle(_scheduler(provider))

    asyncio.run(exercise())


def test_a_party_flooding_a_tarpit_delays_another_partys_callback_by_one_round_only() -> None:
    async def exercise() -> None:
        tarpit = Tarpit()
        provider = _provider(tarpit, callback_concurrency=2)
        attacker = [
            await _negotiation(provider, ALICE, f"a{index}", automatic=True, tarpit=True) for index in range(16)
        ]
        with pytest.raises(DspProtocolError) as refused:
            await _negotiation(provider, ALICE, "a16", automatic=True, tarpit=True)
        _assert_refused(refused, "too-many-callbacks")
        await _until(lambda: len(tarpit.waiting) == 2)
        victim = await _negotiation(provider, BOB, "v1", automatic=True)
        scheduler = _scheduler(provider)
        assert (scheduler.pending(ALICE), scheduler.pending(BOB)) == (16, 1)
        released = 0
        while not tarpit.for_process(victim):
            calls = len(tarpit.calls)
            tarpit.release_one()
            released += 1
            await _until(lambda: len(tarpit.calls) > calls)  # noqa: B023  # awaited before the next iteration
        # The two running attacker deliveries, then one more attacker turn, then the victim's.
        assert released == 2
        dispatched = [str(document["providerPid"]) for _url, document in tarpit.calls]
        assert dispatched == [*attacker[:3], victim]
        await _until(lambda: provider._state._core._negotiations[victim].state == "AGREED")
        assert scheduler.pending(ALICE) == 14
        while tarpit.waiting or scheduler.total:
            tarpit.release_all()
            await asyncio.sleep(0)
        await provider.drain_automatic()
        assert dispatched + [pid for pid in attacker if pid not in dispatched] == [
            str(document["providerPid"]) for _url, document in tarpit.calls
        ]
        assert all(provider._state._core._negotiations[pid].state == "AGREED" for pid in attacker)

    asyncio.run(exercise())


def test_round_robin_keeps_each_partys_order_and_forgets_empty_queues() -> None:
    async def exercise() -> None:
        tarpit = Tarpit()
        provider = _provider(tarpit, callback_concurrency=1)
        first = await _negotiation(provider, CAROL, "hold", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        alice = [await _negotiation(provider, ALICE, f"a{index}", automatic=True) for index in range(3)]
        bob = [await _negotiation(provider, BOB, f"b{index}", automatic=True) for index in range(2)]
        scheduler = _scheduler(provider)
        assert list(scheduler._ring) == [ALICE, BOB]
        tarpit.release_all()
        await provider.drain_automatic()
        order = [str(document["providerPid"]) for _url, document in tarpit.calls]
        assert order == [first, alice[0], bob[0], alice[1], bob[1], alice[2]]
        assert (scheduler._queues, list(scheduler._ring), scheduler._live.by_party, scheduler.total) == ({}, [], {}, 0)

    asyncio.run(exercise())


def test_expiry_terminations_are_background_deliveries_bounded_apart_from_live_callbacks() -> None:
    async def exercise() -> None:
        tarpit, clock = Tarpit(), Clock()
        provider = _provider(tarpit, clock, callback_concurrency=2, pending_callbacks_per_party=2, pending_callbacks=3)
        alice = [await _negotiation(provider, ALICE, f"a{index}", expires=EXPIRY, tarpit=True) for index in range(3)]
        bob = [await _negotiation(provider, BOB, f"b{index}", expires=EXPIRY, tarpit=True) for index in range(2)]
        clock.now = EXPIRY
        # Two of ALICE's (its party bound), then one of BOB's (the total bound); the rest wait for a later run.
        assert await provider.terminate_expired() == 3
        scheduler = _scheduler(provider)
        assert (scheduler.background_total, scheduler.total) == (3, 0)
        assert (scheduler.pending(ALICE, background=True), scheduler.pending(BOB, background=True)) == (2, 1)
        records = provider._state._core._negotiations
        reserved = {pid for pid in (*alice, *bob) if records[pid].pending_transition is not None}
        assert reserved == {*alice[:2], bob[0]}
        assert scheduler.processes() == {("negotiation", pid) for pid in reserved}
        # Background deliveries hold at most half of the two slots: one waits at the tarpit, one slot stays free.
        await _until(lambda: len(tarpit.waiting) == 1)
        assert len(scheduler._running) == 1
        assert await provider.terminate_expired() == 0
        # A live party is admitted, and its callback is delivered while the terminations wait.
        live = await _negotiation(provider, CAROL, automatic=True)
        await _until(lambda: records[live].state == "AGREED" and scheduler.total == 0)
        assert (scheduler.background_total, len(tarpit.waiting)) == (3, 1)
        while scheduler.background_total:
            tarpit.release_all()
            await asyncio.sleep(0)
        assert await provider.terminate_expired() == 2
        while scheduler.background_total:
            tarpit.release_all()
            await asyncio.sleep(0)
        await provider.drain_automatic()
        assert tarpit.types().count("ContractNegotiationTerminationMessage") == 5
        for pid in (*alice, *bob):
            assert (records[pid].state, records[pid].pending_transition, records[pid].delivery.out_of_sync) == (
                "TERMINATED",
                None,
                False,
            )
            assert records[pid].terminal_at == EXPIRY
        _assert_scheduler_idle(scheduler)

    asyncio.run(exercise())


def test_a_thousand_expired_tarpit_processes_never_lock_a_live_party_out() -> None:
    """Default limits: 2 expired parties with 600 processes each, every termination to a host that never answers."""

    async def exercise() -> None:
        tarpit, clock = Tarpit(), Clock()
        provider = _provider(tarpit, clock)
        for consumer in (ALICE, BOB):
            for index in range(600):
                await _negotiation(provider, consumer, f"p{index}", expires=EXPIRY, tarpit=True)
        clock.now = EXPIRY
        per_party = provider.limits["pending_callbacks_per_party"]
        assert await provider.terminate_expired() == 2 * per_party
        scheduler = _scheduler(provider)
        await _until(lambda: len(tarpit.waiting) == provider.limits["callback_concurrency_per_host"])
        assert (scheduler.total, scheduler.background_total) == (0, 2 * per_party)
        assert await provider.terminate_expired() == 0
        # Every live request is admitted and its callback delivered while the terminations wait.
        live = await _negotiation(provider, CAROL, "live", automatic=True)
        await _until(lambda: provider._state._core._negotiations[live].state == "AGREED")
        verified = _message("ContractAgreementVerificationMessage", providerPid=live, consumerPid="live")
        await provider.verify_agreement(live, verified, consumer=CAROL)
        await _until(lambda: provider._state._core._negotiations[live].state == "FINALIZED")
        agreement = provider._state._core._negotiations[live].agreement
        assert agreement is not None
        created = await provider.request_transfer(_transfer_request(agreement.id, "t1"), consumer=CAROL)
        await _until(lambda: provider._state._core._transfers[str(created["providerPid"])].state == "STARTED")
        assert len(tarpit.waiting) == provider.limits["callback_concurrency_per_host"]
        # After the grace period every record of the expired parties goes, with its waiting terminations.
        clock.now = EXPIRY + timedelta(seconds=provider.limits["expired_party_grace_seconds"])
        assert await provider.evict_records() == 1200
        assert provider._state._core._records_by_party == {CAROL: 2}
        _assert_scheduler_idle(scheduler)
        tarpit.release_all()

    asyncio.run(exercise())


def test_a_party_whose_oldest_callback_waits_for_its_host_does_not_hold_up_other_parties() -> None:
    async def exercise() -> None:
        tarpit = Tarpit()
        provider = _provider(tarpit, callback_concurrency=2, callback_concurrency_per_host=1)
        await _negotiation(provider, CAROL, "hold", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        alice = [await _negotiation(provider, ALICE, f"a{index}", automatic=True, tarpit=True) for index in range(2)]
        bob = [await _negotiation(provider, BOB, f"b{index}", automatic=True) for index in range(2)]
        records = provider._state._core._negotiations
        # ALICE is first in turn, but its host is full: both of BOB's callbacks go through the free slot.
        scheduler = _scheduler(provider)
        await _until(lambda: all(records[pid].state == "AGREED" for pid in bob) and not scheduler.pending(BOB))
        assert [delivery.process[1] for delivery in scheduler._queues[ALICE]] == alice
        assert (len(tarpit.calls), scheduler.pending(ALICE), scheduler.pending(BOB)) == (3, 2, 0)
        assert scheduler._running_hosts == {"tarpit.example": 1}
        while scheduler.total:
            tarpit.release_all()
            await asyncio.sleep(0)
        await provider.drain_automatic()
        order = [str(document["providerPid"]) for _url, document in tarpit.calls]
        assert order[3:] == alice
        _assert_scheduler_idle(scheduler)

    asyncio.run(exercise())


def test_a_partys_callback_is_not_held_up_by_its_own_callback_waiting_for_a_full_host() -> None:
    async def exercise() -> None:
        tarpit = Tarpit()
        provider = _provider(tarpit, callback_concurrency=2, callback_concurrency_per_host=1)
        await _negotiation(provider, CAROL, "hold", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        blocked = await _negotiation(provider, ALICE, "a0", automatic=True, tarpit=True)
        free = await _negotiation(provider, ALICE, "a1", automatic=True)
        records = provider._state._core._negotiations
        scheduler = _scheduler(provider)
        await _until(lambda: records[free].state == "AGREED" and scheduler.pending(ALICE) == 1)
        assert [delivery.process[1] for delivery in scheduler._queues[ALICE]] == [blocked]
        tarpit.release_all()
        await _until(lambda: len(tarpit.waiting) == 1)
        tarpit.release_all()
        await provider.drain_automatic()
        assert records[blocked].state == "AGREED"
        _assert_scheduler_idle(scheduler)

    asyncio.run(exercise())


def test_a_live_callback_is_delivered_while_the_background_slots_are_full() -> None:
    """A party's own termination, waiting for a background slot, does not hold up its consumer's callback."""

    async def exercise() -> None:
        tarpit, clock = Tarpit(), Clock()
        provider = _provider(tarpit, clock, callback_concurrency=4)
        for index in range(2):
            await _negotiation(provider, BOB, f"e{index}", expires=EXPIRY, tarpit=True)
        clock.now = EXPIRY
        assert await provider.terminate_expired() == 2
        await _until(lambda: len(tarpit.waiting) == 2)
        scheduler = _scheduler(provider)
        assert scheduler._running_background == 2
        failing = _message("ContractRequestMessage", consumerPid="f1", callbackAddress=FAILING, offer=OFFER)
        failed = str((await provider.request_negotiation(failing, consumer=ALICE))["providerPid"])
        await _until(lambda: scheduler.pending(ALICE) == 0 and scheduler.pending(ALICE, background=True) == 1)
        # ALICE's termination waits for a background slot at the head of its queue.
        assert [(delivery.process[1], delivery.background) for delivery in scheduler._queues[ALICE]] == [(failed, True)]
        live = await _negotiation(provider, ALICE, "l1", automatic=True)
        records = provider._state._core._negotiations
        await _until(lambda: records[live].state == "AGREED")
        assert (len(tarpit.waiting), scheduler._running_background, records[failed].state) == (2, 2, "REQUESTED")
        tarpit.release_all()
        await provider.drain_automatic()
        assert records[failed].state == "TERMINATED"
        _assert_scheduler_idle(scheduler)

    asyncio.run(exercise())


def test_deliveries_of_one_process_keep_their_order_when_the_first_cannot_start() -> None:
    async def exercise() -> None:
        scheduler = CallbackScheduler(concurrency=2, per_host=1, per_party=4, total=8)
        started: list[str] = []
        gate = asyncio.Event()

        def delivery(name: str, party: str, process: str, host: str) -> Delivery:
            async def run() -> None:
                started.append(name)
                await gate.wait()

            async def exhausted(_deferred: DeferredDelivery) -> None:
                return None

            return Delivery(party=party, process=("transfer", process), host=host, run=run, exhausted=exhausted)

        scheduler.submit(delivery("hold", CAROL, "z", "h1"), admitted=False)
        for name, process, host in (("x1", "x", "h1"), ("x2", "x", "h2"), ("y1", "y", "h2")):
            scheduler.submit(delivery(name, ALICE, process, host), admitted=False)
        await _until(lambda: len(started) == 2)
        # x1 waits for its host, x2 waits behind x1, and y1 takes the free slot.
        assert started == ["hold", "y1"]
        assert [queued.process[1] for queued in scheduler._queues[ALICE]] == ["x", "x"]
        gate.set()
        await scheduler.drain()
        assert started == ["hold", "y1", "x1", "x2"]
        _assert_scheduler_idle(scheduler)

    asyncio.run(exercise())


def test_with_the_default_sender_a_tarpit_flood_does_not_delay_another_hosts_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default limits and the real poster: the scheduler keeps the poster's per-host slots from blocking anyone.

    Asserted bound: the victim's callback is attempted while every tarpit attempt still waits within its
    first ``total_timeout``, that is, within one ``total_timeout`` of its request, with none of the tarpit
    deliveries having to finish first.
    """
    tarpit_attempts: list[str] = []
    victim_attempts: list[int] = []

    async def resolver(_target: object, _timeout: float) -> tuple[_ResolvedAddress, ...]:
        return (_ResolvedAddress(socket.AF_INET, ("203.0.113.1", 443)),)

    async def connector(target: object, _address: object, _timeout: float) -> object:
        if getattr(target, "hostname", "") == "tarpit.example":
            tarpit_attempts.append("attempt")
            await asyncio.sleep(3600)
        victim_attempts.append(len(tarpit_attempts))
        raise WebhookTransportError("the victim's host is not listening")

    total_timeout = 3600.0
    monkeypatch.setattr(
        dsp_provider,
        "DefaultCallbackSender",
        partial(PinnedHttpsJsonPoster, total_timeout=total_timeout, resolver=resolver, connector=connector),
    )

    async def exercise() -> None:
        provider = DspProvider(
            config(),
            publications=(DspPublicationRecord(dataset=ONE),),
            authenticator=PartyAuthenticator(),
            state=SingleProcessMemoryStateHandler(),
            utc_clock=Clock(),
        )
        per_host = provider.limits["callback_concurrency_per_host"]
        attackers = (ALICE, BOB)
        for consumer in attackers:
            for index in range(provider.limits["pending_callbacks_per_party"]):
                await provider.request_negotiation(_tarpit_request(f"a{index}"), consumer=consumer)
        scheduler = _scheduler(provider)
        await _until(lambda: len(tarpit_attempts) == per_host)
        assert (len(scheduler._running), scheduler.total) == (per_host, 2 * 16)
        start = time.monotonic()
        victim = await provider.request_negotiation(_negotiation_request("v1"), consumer=CAROL)
        async with asyncio.timeout(30):
            while not victim_attempts:
                await asyncio.sleep(0.001)
        assert time.monotonic() - start < total_timeout
        # No tarpit delivery ended or was added: the victim did not wait for any of them.
        assert victim_attempts[0] == per_host == len(tarpit_attempts)
        assert scheduler._running_hosts["tarpit.example"] == per_host
        await provider.cancel_automatic()
        record = provider._state._core._negotiations[str(victim["providerPid"])]
        assert record.delivery.out_of_sync
        _assert_scheduler_idle(scheduler)
        provider._close_default_sender()

    asyncio.run(exercise())


def test_the_termination_after_a_failed_callback_is_a_separate_background_delivery() -> None:
    async def exercise() -> None:
        tarpit = Tarpit()
        provider = _provider(tarpit, callback_concurrency=1, pending_callbacks_per_party=1)
        await _negotiation(provider, CAROL, "hold", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        failing = _message("ContractRequestMessage", consumerPid="f1", callbackAddress=FAILING, offer=OFFER)
        failed = str((await provider.request_negotiation(failing, consumer=ALICE))["providerPid"])
        await _negotiation(provider, BOB, "b1", automatic=True, tarpit=True)
        tarpit.release_one()
        # The agreement fails twice; its slot then goes to BOB, and the termination waits in ALICE's queue.
        await _until(lambda: len(tarpit.waiting) == 1)
        scheduler = _scheduler(provider)
        assert tarpit.types()[1:] == ["ContractAgreementMessage"] * 3
        record = provider._state._core._negotiations[failed]
        assert (record.state, record.delivery.out_of_sync) == ("REQUESTED", True)
        assert (scheduler.pending(ALICE), scheduler.pending(ALICE, background=True)) == (0, 1)
        assert ("negotiation", failed) in scheduler.processes()
        # The termination took no live admission: ALICE may have another callback admitted.
        await _negotiation(provider, ALICE, "a2", automatic=True)
        tarpit.release_all()
        await provider.drain_automatic()
        assert tarpit.for_process(failed) == [
            "ContractAgreementMessage",
            "ContractAgreementMessage",
            "ContractNegotiationTerminationMessage",
        ]
        record = provider._state._core._negotiations[failed]
        assert (record.state, record.delivery.out_of_sync, record.terminal_at) == ("TERMINATED", False, NOW)
        _assert_scheduler_idle(scheduler)

    asyncio.run(exercise())


# Capacity errors of the callback sender.


def test_a_capacity_error_queues_the_callback_again_behind_its_party() -> None:
    async def exercise() -> None:
        tarpit = Tarpit()
        provider = _provider(tarpit, callback_concurrency=1)
        hold = await _negotiation(provider, CAROL, "hold", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        first = await _negotiation(provider, ALICE, "a1", automatic=True)
        second = await _negotiation(provider, ALICE, "a2", automatic=True)
        tarpit.capacity_errors = 1
        tarpit.release_all()
        await provider.drain_automatic()
        order = [str(document["providerPid"]) for _url, document in tarpit.calls]
        assert order == [hold, first, second, first]
        for pid in (first, second):
            record = provider._state._core._negotiations[pid]
            assert (record.state, record.delivery) == ("AGREED", DeliveryStatus())
        assert _scheduler(provider).total == 0

    asyncio.run(exercise())


@pytest.mark.parametrize("kind", ["negotiation", "transfer"])
def test_a_callback_finding_no_capacity_is_given_up_in_sync_without_termination(
    kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def exercise() -> str:
        tarpit = Tarpit()
        provider = _provider(tarpit)
        if kind == "negotiation":
            sent = len(tarpit.calls)
            tarpit.capacity_errors = 100
            pid = await _negotiation(provider, ALICE, automatic=True)
            expected = "ContractAgreementMessage"
        else:
            _negotiation_pid, agreement = await _finalized(provider)
            sent = len(tarpit.calls)
            tarpit.capacity_errors = 100
            created = await provider.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)
            pid = str(created["providerPid"])
            expected = "TransferStartMessage"
        await provider.drain_automatic()
        assert tarpit.types()[sent:] == [expected] * (1 + MAX_DEFERRALS)
        state = provider._state
        record: NegotiationRecord | TransferRecord = (
            state._core._negotiations[pid] if kind == "negotiation" else state._core._transfers[pid]
        )
        assert (record.state, record.pending_transition, record.delivery) == ("REQUESTED", None, DeliveryStatus())
        assert _scheduler(provider).total == 0
        assert provider._state._core._data_credentials == {}
        return pid

    with caplog.at_level(logging.WARNING, logger="httk.serve.dsp.provider"):
        pid = asyncio.run(exercise())
    # Besides the warning of a provider without an agreement store, at its first finalization.
    (warning,) = (record for record in caplog.records if "agreement_store" not in record.getMessage())
    assert warning.levelno == logging.WARNING
    assert warning.getMessage().startswith(
        "automatic DSP callback was not delivered: the callback sender had no capacity"
    )
    assert f"providerPid={pid!r}" in warning.getMessage()


def test_an_expiry_termination_finding_no_capacity_keeps_its_process_for_a_later_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def exercise() -> None:
        tarpit, clock = Tarpit(), Clock()
        provider = _provider(tarpit, clock)
        pid = await _negotiation(provider, ALICE, expires=EXPIRY)
        clock.now = EXPIRY
        tarpit.capacity_errors = 100
        assert await provider.terminate_expired() == 1
        await provider.drain_automatic()
        assert tarpit.types() == ["ContractNegotiationTerminationMessage"] * (1 + MAX_DEFERRALS)
        record = provider._state._core._negotiations[pid]
        assert (record.state, record.pending_transition, record.delivery) == ("REQUESTED", None, DeliveryStatus())
        assert_claims_held(provider._state, provider, settled=True)
        tarpit.capacity_errors = 0
        assert await provider.terminate_expired() == 1
        await provider.drain_automatic()
        record = provider._state._core._negotiations[pid]
        assert (record.state, record.delivery.out_of_sync) == ("TERMINATED", False)

    with caplog.at_level(logging.WARNING, logger="httk.serve.dsp.provider"):
        asyncio.run(exercise())
    assert [record.levelno for record in caplog.records] == [logging.WARNING]


# Shutdown and responses that are never sent.


def test_shutdown_cancels_queued_and_running_callbacks_and_settles_every_reservation() -> None:
    async def exercise() -> None:
        tarpit, clock = Tarpit(), Clock()
        provider = _provider(tarpit, clock, callback_concurrency=1)
        expired = await _negotiation(provider, BOB, "e1", expires=EXPIRY)
        running, *queued = [
            await _negotiation(provider, ALICE, f"a{index}", automatic=True, tarpit=True) for index in range(3)
        ]
        await _until(lambda: len(tarpit.waiting) == 1)
        clock.now = EXPIRY
        assert await provider.terminate_expired() == 1
        assert provider._state._core._negotiations[expired].pending_transition is not None
        await provider.cancel_automatic()
        records = provider._state._core._negotiations
        assert (records[running].state, records[running].pending_transition) == ("REQUESTED", None)
        assert records[running].delivery.out_of_sync
        assert records[running].delivery.last_error == "callback delivery was cancelled"
        for pid in queued:
            assert (records[pid].state, records[pid].pending_transition, records[pid].delivery) == (
                "REQUESTED",
                None,
                DeliveryStatus(),
            )
        assert (records[expired].state, records[expired].pending_transition) == ("TERMINATED", None)
        assert records[expired].delivery.out_of_sync
        assert records[expired].delivery.last_error == "callback delivery was cancelled"
        scheduler = _scheduler(provider)
        assert (scheduler.total, scheduler.processes(), scheduler._queues, scheduler._running) == (
            0,
            frozenset(),
            {},
            {},
        )
        assert tarpit.types() == ["ContractAgreementMessage"]
        assert_claims_held(provider._state, provider, settled=True)

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["never-released", "handler-failed"])
def test_the_admission_of_a_callback_whose_response_is_not_sent_is_given_back(
    failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tarpit = Tarpit()
    provider = _provider(tarpit, pending_callbacks_per_party=1)
    if failure == "never-released":

        async def never(_batch: object) -> None:
            return None

        monkeypatch.setattr(provider, "release_automatic", never)
    else:

        def broken(_record: object) -> dict[str, JsonValue]:
            raise RuntimeError("serialization failed after the callback was admitted")

        monkeypatch.setattr("httk.serve.dsp.provider.serialize_negotiation", broken)
    with TestClient(create_dsp_app(provider), base_url=BASE, raise_server_exceptions=False) as client:
        for consumer_pid in ("n1", "n2"):
            response = client.post(
                "/2025-1/negotiations/request", json=_negotiation_request(consumer_pid), headers=as_party("alice")
            )
            assert response.status_code == (201 if failure == "never-released" else 500), response.text
            assert _scheduler(provider).total == 0
        assert client.portal is not None
        client.portal.call(provider.drain_automatic)
        assert_claims_held(provider._state, provider, settled=True)
    assert tarpit.calls == []


# Retention and eviction.


def test_terminal_processes_are_evicted_after_the_terminal_retention() -> None:
    async def exercise() -> None:
        tarpit, clock = Tarpit(), Clock()
        provider = _provider(tarpit, clock, automatic=False, terminal_retention_seconds=100)
        terminated = await _negotiation(provider, ALICE, "n1")
        await provider.receive_negotiation_termination(
            terminated, _consumer_termination("negotiation", terminated, "n1"), consumer=ALICE
        )
        finalized, agreement = await _finalized(provider)
        completed = await _transfer(provider, agreement, "t1", start=True)
        await provider.receive_transfer_completion(
            completed,
            _message("TransferCompletionMessage", providerPid=completed, consumerPid="t1"),
            consumer=ALICE,
        )
        abandoned = await _transfer(provider, agreement, "t2")
        await provider.receive_transfer_termination(
            abandoned, _consumer_termination("transfer", abandoned, "t2"), consumer=ALICE
        )
        running = await _transfer(provider, agreement, "t3", start=True)
        state = provider._state
        assert state._core._negotiations[terminated].terminal_at == NOW
        assert state._core._negotiations[finalized].terminal_at == NOW
        assert state._core._transfers[completed].terminal_at == NOW
        assert state._core._transfers[running].terminal_at is None
        clock.now = NOW + timedelta(seconds=99)
        assert await provider.evict_records() == 0
        clock.now = NOW + timedelta(seconds=100)
        assert await provider.evict_records() == 3
        assert set(state._core._negotiations) == {finalized}
        assert set(state._core._transfers) == {running}
        with pytest.raises(DspProtocolError) as missing:
            await provider.get_negotiation(terminated, consumer=ALICE)
        assert missing.value.as_document() == process_not_found("negotiation").as_document()
        with pytest.raises(DspProtocolError) as missing:
            await provider.get_transfer(completed, consumer=ALICE)
        assert missing.value.as_document() == process_not_found("transfer").as_document()
        _assert_indexes_resolve(state)

    asyncio.run(exercise())


def test_a_finalized_agreement_of_a_party_that_never_expires_is_evicted_after_its_retention() -> None:
    async def exercise() -> None:
        clock = Clock()
        provider = _provider(Tarpit(), clock, automatic=False, agreement_retention_seconds=1000, processes_per_party=2)
        finalized, agreement = await _finalized(provider)
        transfer = await _transfer(provider, agreement, "t1", start=True)
        clock.now = NOW + timedelta(seconds=1000)
        # The agreement is still used by a transfer that is not terminal.
        assert await provider.evict_records() == 0
        with pytest.raises(DspProtocolError) as refused:
            await _negotiation(provider, ALICE, "n2")
        _assert_refused(refused, "too-many-processes")
        await provider.receive_transfer_completion(
            transfer, _message("TransferCompletionMessage", providerPid=transfer, consumerPid="t1"), consumer=ALICE
        )
        assert await provider.evict_records() == 1
        assert finalized not in provider._state._core._negotiations
        assert await provider._state.agreement(ALICE, agreement) is None
        # The completed transfer stays for its own retention; its agreement is unknown now.
        assert provider._state._core._transfers[transfer].state == "COMPLETED"
        with pytest.raises(DspProtocolError) as unknown:
            await provider.request_transfer(_transfer_request(agreement, "t2"), consumer=ALICE)
        assert unknown.value.as_document() == process_not_found("transfer").as_document()
        # Eviction made room for a new process.
        await _negotiation(provider, ALICE, "n2")
        _assert_indexes_resolve(provider._state)

    asyncio.run(exercise())


def test_finalized_agreements_follow_the_party_expiry() -> None:
    async def exercise() -> None:
        clock = Clock()
        provider = _provider(Tarpit(), clock, automatic=False, agreement_retention_seconds=10)
        kept, _kept_agreement = await _finalized(provider, BOB, expires=EXPIRY + timedelta(days=30))
        finalized, agreement = await _finalized(provider, ALICE, expires=EXPIRY)
        used, used_agreement = await _finalized(provider, ALICE, "f2", expires=EXPIRY)
        transfer = await _transfer(provider, used_agreement, "t1", expires=EXPIRY, start=True)
        open_negotiation = await _negotiation(provider, ALICE, "n1", expires=EXPIRY)
        clock.now = EXPIRY - timedelta(seconds=1)
        # A finalized negotiation of an unexpired, expiring party is kept whatever its age.
        assert await provider.evict_records() == 0
        clock.now = EXPIRY
        # Once the party expired, its unused agreements go at once; open processes and used agreements stay.
        assert await provider.evict_records() == 1
        assert finalized not in provider._state._core._negotiations
        assert {used, open_negotiation, kept} <= set(provider._state._core._negotiations)
        assert transfer in provider._state._core._transfers
        assert await provider.terminate_expired() == 2
        await provider.drain_automatic()
        assert await provider.evict_records() == 1  # the used agreement, once its transfer is terminated
        assert used not in provider._state._core._negotiations
        assert {open_negotiation, kept} <= set(provider._state._core._negotiations)
        assert transfer in provider._state._core._transfers
        with pytest.raises(DspProtocolError) as unknown:
            await provider.request_transfer(_transfer_request(agreement, "t2"), consumer=ALICE)
        assert unknown.value.status_code == 404
        _assert_indexes_resolve(provider._state)

    asyncio.run(exercise())


def test_every_record_of_a_party_expired_beyond_its_grace_is_evicted_and_its_callbacks_abandoned() -> None:
    async def exercise() -> None:
        tarpit, clock = Tarpit(), Clock()
        provider = _provider(tarpit, clock, callback_concurrency=1, expired_party_grace_seconds=3600)
        finalized, agreement = await _finalized(provider, ALICE, expires=EXPIRY)
        transfer = await _transfer(provider, agreement, "t1", expires=EXPIRY, start=True)
        running = await _negotiation(provider, ALICE, "n1", expires=EXPIRY, tarpit=True)
        queued = await _negotiation(provider, ALICE, "n2", expires=EXPIRY, tarpit=True)
        bob = await _negotiation(provider, BOB, "b1")
        clock.now = EXPIRY
        assert await provider.terminate_expired() == 3
        # The transfer's termination is delivered at once, then one negotiation's waits at the tarpit.
        await _until(lambda: len(tarpit.waiting) == 1)
        scheduler = _scheduler(provider)
        assert scheduler.processes() == {("negotiation", running), ("negotiation", queued)}
        state = provider._state
        clock.now = EXPIRY + timedelta(seconds=3599)
        # Within the grace period only the unused agreement of the expired party goes; the
        # terminated transfer stays for its terminal retention, the open processes for their terminations.
        assert await provider.evict_records() == 1
        assert finalized not in state._core._negotiations
        assert {running, queued, bob} == set(state._core._negotiations)
        assert state._core._transfers[transfer].state == "TERMINATED"
        clock.now = EXPIRY + timedelta(seconds=3600)
        assert await provider.evict_records() == 3
        assert set(state._core._negotiations) == {bob}
        assert state._core._transfers == {}
        assert (state._core._agreements, state._core._transfers_by_consumer, state._core._data_credentials) == (
            {},
            {},
            {},
        )
        assert state._core._records_by_party == {BOB: 1}
        assert (scheduler.total, scheduler.processes(), scheduler._queues, list(scheduler._ring)) == (
            0,
            frozenset(),
            {},
            [],
        )
        assert tarpit.types().count("ContractNegotiationTerminationMessage") == 1  # the queued one was abandoned
        _assert_indexes_resolve(state)
        await provider.drain_automatic()

    asyncio.run(exercise())


@pytest.mark.parametrize("outcome", ["released", "discarded"])
def test_a_process_whose_callback_is_held_for_its_response_is_kept_for_a_later_eviction_run(outcome: str) -> None:
    """Eviction of an expired party returns although the response hook holding its callback has not run yet."""

    async def exercise() -> None:
        tarpit, clock = Tarpit(), Clock()
        provider = _provider(tarpit, clock)
        batch = provider.automatic_batch()
        created = await provider.request_negotiation(
            _negotiation_request("n1"), consumer=ALICE, consumer_expires_at=EXPIRY, _automatic_batch=batch
        )
        pid = str(created["providerPid"])
        scheduler = _scheduler(provider)
        assert ("negotiation", pid) in scheduler.processes()
        abandon = scheduler.abandon
        calls: list[int] = []

        async def counted(processes: frozenset[tuple[str, str]]) -> int:
            assert len(calls) < 3, "evict_records keeps abandoning a held callback"
            calls.append(await abandon(processes))  # type: ignore[arg-type]
            return calls[-1]

        scheduler.abandon = counted  # type: ignore[method-assign]
        clock.now = EXPIRY + timedelta(seconds=provider.limits["expired_party_grace_seconds"])
        assert await provider.evict_records() == 0
        assert calls == [0]
        assert pid in provider._state._core._negotiations
        if outcome == "released":
            await provider.release_automatic(batch)
            assert await provider.evict_records() == 1
            assert calls == [0, 1]
        else:
            provider._discard_automatic(batch)
            assert await provider.evict_records() == 1
            assert calls == [0]
        assert provider._state._core._negotiations == {}
        await provider.drain_automatic()
        _assert_scheduler_idle(scheduler)
        assert tarpit.calls == []
        assert_claims_held(provider._state, provider, settled=True)

    asyncio.run(exercise())


def test_a_terminal_process_with_a_queued_callback_is_kept_until_the_callback_settles() -> None:
    async def exercise() -> None:
        tarpit, clock = Tarpit(), Clock()
        provider = _provider(tarpit, clock, callback_concurrency=1, terminal_retention_seconds=1)
        await _negotiation(provider, CAROL, "hold", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        pid = await _negotiation(provider, ALICE, "n1", automatic=True)
        await provider.receive_negotiation_termination(
            pid, _consumer_termination("negotiation", pid, "n1"), consumer=ALICE
        )
        clock.now = NOW + timedelta(seconds=10)
        assert await provider.evict_records() == 0
        assert pid in provider._state._core._negotiations
        tarpit.release_all()
        await provider.drain_automatic()
        assert await provider.evict_records() == 1
        assert pid not in provider._state._core._negotiations

    asyncio.run(exercise())


class FailingClock(Clock):
    """Provider clock that returns no datetime while ``failing``."""

    def __init__(self) -> None:
        super().__init__()
        self.failing = False

    def __call__(self) -> datetime:
        return "not a datetime" if self.failing else self.now  # type: ignore[return-value]


def test_a_clock_failing_while_a_process_settles_never_leaves_its_reservation_pending(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def exercise() -> None:
        tarpit, clock = Tarpit(), FailingClock()
        provider = _provider(tarpit, clock, automatic=False, terminal_retention_seconds=1)
        by_provider = await _negotiation(provider, ALICE, "n1")
        by_consumer = await _negotiation(provider, ALICE, "n2")
        clock.failing = True
        await provider.terminate_negotiation(by_provider)
        await provider.receive_negotiation_termination(
            by_consumer, _consumer_termination("negotiation", by_consumer, "n2"), consumer=ALICE
        )
        records = provider._state._core._negotiations
        for pid in (by_provider, by_consumer):
            assert (records[pid].state, records[pid].pending_transition, records[pid].terminal_at) == (
                "TERMINATED",
                None,
                None,
            )
        clock.failing = False
        # The first eviction run gives the processes its time as their terminal time; they are retained from then.
        clock.now = NOW + timedelta(days=400)
        assert await provider.evict_records() == 0
        assert all(records[pid].terminal_at == clock.now for pid in (by_provider, by_consumer))
        clock.now += timedelta(seconds=1)
        assert await provider.evict_records() == 2
        assert provider._state._core._records_by_party == {}

    with caplog.at_level(logging.ERROR, logger="httk.serve.dsp.provider"):
        asyncio.run(exercise())
    assert [record.getMessage() for record in caplog.records] == [
        "utc_clock failed while a DSP negotiation process became terminal; its terminal time is left unset"
    ] * 2


def test_a_repeated_request_for_an_evicted_transfer_is_a_new_transfer() -> None:
    async def exercise() -> None:
        tarpit, clock = Tarpit(), Clock()
        provider = _provider(tarpit, clock, terminal_retention_seconds=10)
        _pid, agreement = await _finalized(provider)
        evicted = await _transfer(provider, agreement, "t1", start=True)
        await provider.receive_transfer_completion(
            evicted, _message("TransferCompletionMessage", providerPid=evicted, consumerPid="t1"), consumer=ALICE
        )
        clock.now = NOW + timedelta(seconds=10)
        assert await provider.evict_records() == 1
        created = await provider.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)
        await provider.drain_automatic()
        transfer = str(created["providerPid"])
        assert transfer != evicted
        assert (provider._state._core._transfers[transfer].state, tarpit.for_process(transfer)) == (
            "STARTED",
            ["TransferStartMessage"],
        )

    asyncio.run(exercise())


def test_an_evicted_process_answers_the_uniform_404_over_http() -> None:
    clock = Clock()
    provider = _provider(Tarpit(), clock, automatic=False, terminal_retention_seconds=1)
    with TestClient(create_dsp_app(provider), base_url=BASE) as client:
        created = client.post(
            "/2025-1/negotiations/request", json=_negotiation_request("n1"), headers=as_party("alice")
        )
        assert created.status_code == 201, created.text
        pid = created.json()["providerPid"]
        terminated = client.post(
            f"/2025-1/negotiations/{pid}/termination",
            json=_consumer_termination("negotiation", pid, "n1"),
            headers=as_party("alice"),
        )
        assert terminated.status_code == 200, terminated.text
        assert client.get(f"/2025-1/negotiations/{pid}", headers=as_party("alice")).json()["state"] == "TERMINATED"
        clock.now = NOW + timedelta(seconds=1)
        assert client.portal is not None
        assert client.portal.call(provider.evict_records) == 1
        response = client.get(f"/2025-1/negotiations/{pid}", headers=as_party("alice"))
        assert (response.status_code, response.json()) == (404, process_not_found("negotiation").as_document())


def test_a_data_credential_of_an_evicted_transfer_answers_the_uniform_401(tmp_path: Path) -> None:
    with DataHarness(directory=tmp_path) as harness:
        token = harness.token()
        transfer = harness.secret_transfer(token)
        credential = harness.credential()
        assert harness.granted(credential)
        assert harness.client.portal is not None
        assert harness.client.portal.call(harness.provider._state.evict, harness.record(transfer))
        assert harness.provider._state._core._data_credentials == {}
        assert not harness.granted(credential)  # asserts the data plane's uniform 401 and its challenge


def test_every_index_resolves_after_any_sequence_of_evictions() -> None:
    async def exercise(seed: int) -> None:
        state = SingleProcessMemoryStateHandler()
        await state.register("w", os.getpid(), provider=SERVICE)
        policy = freeze_json({"@id": "offer", "@type": "Offer", "target": "dataset"})
        records: list[NegotiationRecord | TransferRecord] = []
        for index in range(12):
            consumer = (ALICE, BOB, CAROL)[index % 3]
            negotiation = NegotiationRecord(
                f"n{index}",
                f"c{index}",
                CALLBACK,
                "REQUESTED",
                policy,
                consumer,
                None,  # type: ignore[arg-type]
            )
            await state.create_negotiation(negotiation, processes_per_party=None, processes=None)
            if index % 2:
                _record, token = await state.reserve_negotiation(
                    negotiation.provider_pid,
                    expected_states=frozenset({"REQUESTED"}),
                    transition="agreement",
                    token=f"w:n{index}:agreement",
                )
                agreement = AgreementRecord(
                    f"a{index}", policy, "dataset", "provider", consumer, "2026-12-10T00:00:00Z"
                )  # type: ignore[arg-type]
                assert await state.commit_negotiation(
                    negotiation.provider_pid, token, state="AGREED", agreement=agreement
                )
            records.append(negotiation)
            transfer = TransferRecord(f"t{index}", f"c{index}", CALLBACK, f"a{index}", "f", "STARTED", consumer, None)
            stored, created = await state.get_or_create_transfer_for_consumer(
                transfer, processes_per_party=None, processes=None
            )
            assert created
            if index % 3 != 2:
                _record, token = await state.reserve_transfer(
                    stored.provider_pid,
                    expected_states=frozenset({"STARTED"}),
                    transition="start",
                    token=f"w:t{index}:start",
                    data_credential_sha256=f"{index:064x}",
                )
                if index % 3 == 0:
                    assert await state.commit_transfer(stored.provider_pid, token, state="STARTED")
                    _record, _token = await state.reserve_transfer(
                        stored.provider_pid,
                        expected_states=frozenset({"STARTED"}),
                        transition="start",
                        token=f"w:t{index}:restart",
                        data_credential_sha256=f"{index + 100:064x}",
                    )
            records.append(transfer)
        _assert_indexes_resolve(state)
        assert len(state._core._data_credentials) == 12
        random.Random(seed).shuffle(records)
        for record in records:
            assert await state.evict(record)
            assert not await state.evict(replace(record))
            _assert_indexes_resolve(state)
        assert (state._core._negotiations, state._core._transfers) == ({}, {})
        assert (state._core._agreements, state._core._transfers_by_consumer, state._core._data_credentials) == (
            {},
            {},
            {},
        )
        assert state._core._records_by_party == {}

    for seed in range(5):
        asyncio.run(exercise(seed))


class RandomSender:
    """Callback sender with random outcomes: capacity errors, transport failures, refusals, waits and acknowledgements."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.waiting: list[asyncio.Event] = []
        self.settling = False

    async def __call__(self, _url: str, _document: dict[str, object]) -> int:
        draw = self.rng.random()
        if draw < 0.15:
            raise CallbackCapacityError("no delivery slot became free in time")
        if draw < 0.30:
            raise WebhookTransportError("the consumer could not be reached")
        if draw < 0.45:
            return 500
        if draw < 0.80 and not self.settling:
            event = asyncio.Event()
            self.waiting.append(event)
            await event.wait()
        return 204

    def release_some(self) -> None:
        self.rng.shuffle(self.waiting)
        count = self.rng.randint(0, len(self.waiting))
        for event in self.waiting[:count]:
            event.set()
        del self.waiting[:count]

    def release_all(self) -> None:
        for event in self.waiting:
            event.set()
        self.waiting.clear()


def test_scheduler_and_state_accounting_returns_to_zero_after_any_sequence_of_operations() -> None:
    """Random requests, replays, terminations, deliveries, expiries and evictions leave nothing behind once settled."""
    dave = party("dave")

    async def exercise(seed: int) -> None:
        rng = random.Random(seed)
        sender, clock = RandomSender(rng), Clock()
        limits = {
            "callback_concurrency": rng.randint(1, 4),
            "callback_concurrency_per_host": rng.randint(1, 2),
            "pending_callbacks_per_party": rng.randint(1, 5),
            "pending_callbacks": rng.randint(2, 8),
            "processes_per_party": 50,
            "processes": 120,
            "terminal_retention_seconds": 1,
            "expired_party_grace_seconds": 2,
            # Operations run one after another, so a message waiting for a held callback could only time out.
            "pending_callback_wait_seconds": 0,
        }
        provider = DspProvider(
            config(),
            publications=(DspPublicationRecord(dataset=ONE),),
            authenticator=PartyAuthenticator(),
            state=SingleProcessMemoryStateHandler(),
            callback_sender=sender,
            utc_clock=clock,
            limits=limits,  # type: ignore[arg-type]
        )
        parties = [ALICE, BOB, CAROL, dave]
        expiries = {consumer: None if index % 2 == 0 else EXPIRY for index, consumer in enumerate(parties)}
        processes: dict[str, list[tuple[str, str, str]]] = {consumer: [] for consumer in parties}
        agreements: dict[tuple[str, str], str] = {}
        state = provider._state
        for step in range(rng.randint(30, 120)):
            operation = rng.choice(
                ["negotiation", "tarpit", "verify", "transfer", "replay", "terminate", "release", "release_all"]
                + ["evict", "expire", "terminate_expired", "tick"]
            )
            consumer = rng.choice(parties)
            try:
                if operation in ("negotiation", "tarpit"):
                    callback = TARPIT if operation == "tarpit" else CALLBACK
                    message = _message(
                        "ContractRequestMessage", consumerPid=f"n{step}", callbackAddress=callback, offer=OFFER
                    )
                    created = await provider.request_negotiation(
                        message, consumer=consumer, consumer_expires_at=expiries[consumer]
                    )
                    processes[consumer].append(("negotiation", str(created["providerPid"]), f"n{step}"))
                elif operation == "verify":
                    for kind, pid, consumer_pid in processes[consumer]:
                        record = state._core._negotiations.get(pid)
                        if kind == "negotiation" and record is not None and record.state == "AGREED":
                            verification = _message(
                                "ContractAgreementVerificationMessage", providerPid=pid, consumerPid=consumer_pid
                            )
                            await provider.verify_agreement(pid, verification, consumer=consumer)
                            break
                elif operation == "transfer":
                    for record in list(state._core._negotiations.values()):
                        if record.consumer == consumer and record.state == "FINALIZED" and record.agreement is not None:
                            created = await provider.request_transfer(
                                _transfer_request(record.agreement.id, f"t{step}"),
                                consumer=consumer,
                                consumer_expires_at=expiries[consumer],
                            )
                            processes[consumer].append(("transfer", str(created["providerPid"]), f"t{step}"))
                            agreements[(consumer, f"t{step}")] = record.agreement.id
                            break
                elif operation == "replay":
                    for kind, _pid, consumer_pid in processes[consumer]:
                        if kind == "transfer":
                            replay = _transfer_request(agreements[(consumer, consumer_pid)], consumer_pid)
                            await provider.request_transfer(replay, consumer=consumer)
                            break
                elif operation == "terminate" and processes[consumer]:
                    kind, pid, consumer_pid = rng.choice(processes[consumer])
                    if kind == "negotiation":
                        await provider.receive_negotiation_termination(
                            pid, _consumer_termination(kind, pid, consumer_pid), consumer=consumer
                        )
                    else:
                        await provider.receive_transfer_termination(
                            pid, _consumer_termination(kind, pid, consumer_pid), consumer=consumer
                        )
                elif operation == "release":
                    sender.release_some()
                elif operation == "release_all":
                    sender.release_all()
                elif operation == "evict":
                    await provider.evict_records()
                elif operation == "expire":
                    clock.now = EXPIRY + timedelta(seconds=rng.choice([0, 1, 2, 3]))
                elif operation == "terminate_expired":
                    await provider.terminate_expired()
                else:
                    for _round in range(rng.randint(1, 5)):
                        await asyncio.sleep(0)
            except DspProtocolError as error:
                assert error.status_code in (400, 404, 429), (seed, step, error)
            assert_claims_held(state, provider, quiescent=True)
            await asyncio.sleep(0)
        sender.settling = True
        sender.release_all()
        await provider.drain_automatic()
        scheduler = _scheduler(provider)
        _assert_scheduler_idle(scheduler)
        pending = [
            pid
            for pid, record in (*state._core._negotiations.items(), *state._core._transfers.items())
            if record.pending_transition is not None
        ]
        assert pending == [], seed
        assert_claims_held(state, provider, settled=True)
        _assert_indexes_resolve(state)

    for seed in range(50):
        asyncio.run(exercise(seed))


def test_reservation_tokens_name_their_purpose_and_a_repeated_start_is_not_a_start() -> None:
    async def exercise() -> None:
        tarpit = Tarpit()
        provider = _provider(tarpit)
        _pid, agreement = await _finalized(provider)
        transfer = await _transfer(provider, agreement, "t1", start=True)
        state = provider._state
        reserve = state.reserve_transfer
        tokens: list[tuple[str, str]] = []

        async def recorded(provider_pid: str, **kwargs: object) -> tuple[TransferRecord, str]:
            tokens.append((str(kwargs["transition"]), str(kwargs["token"])))
            return await reserve(provider_pid, **kwargs)  # type: ignore[arg-type]

        state.reserve_transfer = recorded  # type: ignore[method-assign]
        await provider.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)
        await provider.drain_automatic()
        assert tarpit.for_process(transfer) == ["TransferStartMessage", "TransferStartMessage"]
        ((transition, token),) = tokens
        worker, counter, purpose = token.split(":")
        assert (transition, purpose, worker) == ("repeat-start", "repeat-start", provider._worker)
        assert int(counter) > 0

    asyncio.run(exercise())


# Claims: providers sharing one state handler, as the workers of one server do.


def _pair(sender: object, clock: Clock | None = None, **limits: int) -> tuple[DspProvider, DspProvider]:
    """Build two automatically progressing providers over one single-process handler."""
    state = SingleProcessMemoryStateHandler()
    clock = clock or Clock()
    return _provider(sender, clock, state=state, **limits), _provider(sender, clock, state=state, **limits)


def test_a_replay_reaching_another_provider_while_the_start_is_queued_schedules_nothing() -> None:
    async def exercise() -> None:
        tarpit = Tarpit()
        first, second = _pair(tarpit, callback_concurrency=1, pending_callbacks_per_party=1)
        _pid, agreement = await _finalized(first)
        await _negotiation(first, CAROL, "hold", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        created = await first.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)
        transfer = str(created["providerPid"])
        state = first._state
        claim = state._core._transfers[transfer].claim
        assert claim is not None and claim.startswith(f"{first._worker}:") and claim.endswith(":start")
        # The replay reaches the other provider: it schedules nothing and gives its admission back.
        assert await second.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE) == created
        assert (_scheduler(second).total, second._held_claims) == (0, set())
        assert state._core._transfers[transfer].claim == claim
        assert_claims_held(state, first, second, quiescent=True)
        tarpit.release_all()
        await first.drain_automatic()
        assert tarpit.for_process(transfer) == ["TransferStartMessage"]
        assert state._core._transfers[transfer].state == "STARTED"
        # Once settled, the replay is owed a repeated start again, by whichever provider it reaches.
        await second.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)
        await second.drain_automatic()
        assert tarpit.for_process(transfer) == ["TransferStartMessage"] * 2
        for provider in (first, second):
            _assert_scheduler_idle(_scheduler(provider))
        assert_claims_held(state, first, second, settled=True)

    asyncio.run(exercise())


def test_one_providers_eviction_keeps_what_another_provider_holds() -> None:
    async def exercise() -> None:
        tarpit, clock = Tarpit(), Clock()
        first, second = _pair(tarpit, clock, expired_party_grace_seconds=10)
        state = first._state
        reserved = await _negotiation(second, ALICE, "n1", expires=EXPIRY, tarpit=True)
        clock.now = EXPIRY
        # The second provider's expiry termination holds a reservation while it waits at the tarpit.
        assert await second.terminate_expired() == 1
        await _until(lambda: len(tarpit.waiting) == 1)
        # Its agreement, held for a response not sent yet, holds a claim.
        batch = second.automatic_batch()
        created = await second.request_negotiation(
            _negotiation_request("n2"), consumer=ALICE, consumer_expires_at=EXPIRY, _automatic_batch=batch
        )
        claimed = str(created["providerPid"])
        assert state._core._negotiations[reserved].pending_transition is not None
        assert state._core._negotiations[claimed].claim is not None
        assert_claims_held(state, first, second, quiescent=True)
        clock.now = EXPIRY + timedelta(seconds=10)
        assert await first.evict_records() == 0
        assert {reserved, claimed} <= set(state._core._negotiations)
        tarpit.release_all()
        second._discard_automatic(batch)
        await second.drain_automatic()
        assert state._core._negotiations[reserved].state == "TERMINATED"
        assert_claims_held(state, first, second, settled=True)
        assert await first.evict_records() == 2
        assert state._core._negotiations == {}
        assert tarpit.for_process(claimed) == []

    asyncio.run(exercise())


def test_a_manual_commit_through_another_provider_makes_a_queued_automatic_step_a_no_op() -> None:
    async def exercise() -> None:
        tarpit = Tarpit()
        first, second = _pair(tarpit, callback_concurrency=1)
        second.automatic_progression = False
        await _negotiation(first, CAROL, "hold", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        pid = await _negotiation(first, ALICE, "n1", automatic=True)
        state = first._state
        assert state._core._negotiations[pid].claim in first._held_claims
        # The offer commits through the other provider, and the consumer's counter-request returns the
        # process to REQUESTED: the agreement queued at the first provider is no longer owed.
        await second.send_offer(pid)
        assert state._core._negotiations[pid].claim is None
        counter = _message("ContractRequestMessage", providerPid=pid, consumerPid="n1", offer=OFFER)
        await second.counter_request(pid, counter, consumer=ALICE)
        reserve = state.reserve_negotiation
        refused: list[object] = []

        async def recorded(provider_pid: str, **kwargs: object) -> tuple[NegotiationRecord, str]:
            try:
                return await reserve(provider_pid, **kwargs)  # type: ignore[arg-type]
            except Exception as error:
                refused.append((kwargs["transition"], str(error)))
                raise

        state.reserve_negotiation = recorded  # type: ignore[method-assign]
        tarpit.release_all()
        await first.drain_automatic()
        assert refused == [("agreement", "the automatic step no longer holds its claim on the process")]
        assert tarpit.for_process(pid) == ["ContractOfferMessage"]
        record = state._core._negotiations[pid]
        assert (record.state, record.pending_transition, record.delivery) == ("REQUESTED", None, DeliveryStatus())
        assert_claims_held(state, first, second, settled=True)

    asyncio.run(exercise())


def test_a_queued_repeated_start_whose_claim_a_manual_commit_cleared_is_never_sent() -> None:
    """Suspended and resumed meanwhile, the transfer owes one repeated start, to the replay after the resumption."""

    async def exercise() -> None:
        tarpit = Tarpit()
        provider = _provider(tarpit, callback_concurrency=1)
        _pid, agreement = await _finalized(provider)
        transfer = await _transfer(provider, agreement, "t1", start=True)
        await _negotiation(provider, CAROL, "hold", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        await provider.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)  # repeated start queued
        await provider.suspend_transfer(transfer)
        resume = _message("TransferStartMessage", providerPid=transfer, consumerPid="t1")
        await provider.resume_transfer(transfer, resume, consumer=ALICE)
        await provider.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)
        assert_claims_held(provider._state, provider, quiescent=True)
        tarpit.release_all()
        await provider.drain_automatic()
        starts = ["TransferStartMessage", "TransferSuspensionMessage", "TransferStartMessage"]
        assert tarpit.for_process(transfer) == starts
        assert_claims_held(provider._state, provider, settled=True)

    asyncio.run(exercise())


def test_an_automatic_agreement_for_a_withdrawn_offer_terminates_only_while_it_holds_its_claim() -> None:
    async def exercise() -> None:
        tarpit = Tarpit()
        first, second = _pair(tarpit, callback_concurrency=1)
        second.automatic_progression = False
        await _negotiation(first, CAROL, "hold", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        owed = await _negotiation(first, ALICE, "n1", automatic=True)
        stale = await _negotiation(first, ALICE, "n2", automatic=True)
        # The second's claim is cleared by an offer committed elsewhere and a counter-request.
        await second.send_offer(stale)
        counter = _message("ContractRequestMessage", providerPid=stale, consumerPid="n2", offer=OFFER)
        await second.counter_request(stale, counter, consumer=ALICE)
        first._inline_publications = ()  # every dataset withdrawn
        tarpit.release_all()
        await first.drain_automatic()
        core = first._state._core
        assert (tarpit.for_process(owed), core._negotiations[owed].state) == (
            ["ContractNegotiationTerminationMessage"],
            "TERMINATED",
        )
        assert (tarpit.for_process(stale), core._negotiations[stale].state) == (["ContractOfferMessage"], "REQUESTED")
        assert_claims_held(first._state, first, second, settled=True)

    asyncio.run(exercise())


class Broken(Tarpit):
    """Tarpit whose broken host answers every message, terminations too, with ``500``."""

    host = "https://broken.example/callback"

    async def __call__(self, url: str, document: dict[str, object]) -> int:
        if url.startswith(self.host):
            self.calls.append((url, document))
            return 500
        return await super().__call__(url, document)


@pytest.mark.parametrize("kind", ["negotiation", "transfer"])
def test_a_failed_manual_send_keeps_the_claim_of_the_queued_automatic_step(kind: str) -> None:
    """The manual send and its termination both fail: the queued step still holds its claim, and settles it."""

    async def exercise() -> None:
        tarpit = Broken()
        provider = _provider(tarpit, callback_concurrency=1)
        state = provider._state
        _pid, agreement = await _finalized(provider)
        await _negotiation(provider, CAROL, "hold", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        if kind == "negotiation":
            failing = _message("ContractRequestMessage", consumerPid="f2", callbackAddress=Broken.host, offer=OFFER)
            pid = str((await provider.request_negotiation(failing, consumer=ALICE))["providerPid"])
            records: dict[str, NegotiationRecord] | dict[str, TransferRecord] = state._core._negotiations
            manual = provider.send_offer
        else:
            request = {**_transfer_request(agreement, "t1"), "callbackAddress": Broken.host}
            pid = str((await provider.request_transfer(request, consumer=ALICE))["providerPid"])
            records = state._core._transfers
            manual = provider.start_transfer
        claim = records[pid].claim
        assert claim in provider._held_claims
        with pytest.raises(DspProtocolError):
            await manual(pid)
        assert (records[pid].claim, records[pid].delivery.out_of_sync) == (claim, True)
        assert_claims_held(state, provider, quiescent=True)
        tarpit.release_all()
        await provider.drain_automatic()
        assert_claims_held(state, provider, settled=True)

    asyncio.run(exercise())


def test_a_failed_automatic_start_hands_its_claim_to_the_follow_up_termination() -> None:
    async def exercise() -> None:
        tarpit = Tarpit()
        provider = _provider(tarpit)
        state = provider._state
        _pid, agreement = await _finalized(provider)
        reserve = state.reserve_transfer
        reserves: list[tuple[object, object, object]] = []

        async def recorded(provider_pid: str, **kwargs: object) -> tuple[TransferRecord, str]:
            reserves.append((kwargs["transition"], kwargs["claim"], state._core._transfers[provider_pid].claim))
            return await reserve(provider_pid, **kwargs)  # type: ignore[arg-type]

        state.reserve_transfer = recorded  # type: ignore[method-assign]
        request = {**_transfer_request(agreement, "t1"), "callbackAddress": FAILING}
        pid = str((await provider.request_transfer(request, consumer=ALICE))["providerPid"])
        await provider.drain_automatic()
        (start, start_claim, _held), termination = reserves
        assert start == "start" and str(start_claim).endswith(":start")
        follow_up = termination[1]
        assert str(follow_up).startswith(f"{provider._worker}:") and str(follow_up).endswith(":termination")
        assert termination == ("termination", follow_up, follow_up)
        assert tarpit.for_process(pid)[-1] == "TransferTerminationMessage"
        record = state._core._transfers[pid]
        assert (record.state, record.delivery.out_of_sync) == ("TERMINATED", False)
        assert_claims_held(state, provider, settled=True)

    asyncio.run(exercise())


def test_a_delivery_whose_claim_settlement_fails_is_logged_and_held_no_longer(caplog: pytest.LogCaptureFixture) -> None:
    """A failing ``disown``, after the agreement committed, is logged rather than swallowed."""

    async def exercise() -> None:
        provider = _provider(Tarpit())
        state = provider._state

        async def broken(*_args: object) -> bool:
            raise RuntimeError("state handler unavailable")

        state.disown = broken  # type: ignore[method-assign]
        with caplog.at_level(logging.ERROR, logger="httk.serve.dsp._scheduler"):
            pid = await _negotiation(provider, ALICE, automatic=True)
            await provider.drain_automatic()
        (logged,) = [record for record in caplog.records if record.name == "httk.serve.dsp._scheduler"]
        assert logged.exc_info is not None and str(logged.exc_info[1]) == "state handler unavailable"
        assert state._core._negotiations[pid].state == "AGREED"
        assert provider._held_claims == set()

    asyncio.run(exercise())


def test_discarding_a_batch_whose_event_loop_has_closed_gives_its_admissions_back() -> None:
    """The callbacks' claims are left on their processes, for recovery; nothing is raised or left pending."""
    provider = _provider(Tarpit())
    batch = provider.automatic_batch()

    async def first() -> str:
        created = await provider.request_negotiation(_negotiation_request("n1"), consumer=ALICE, _automatic_batch=batch)
        return str(created["providerPid"])

    pid = asyncio.run(first())
    scheduler = _scheduler(provider)
    assert scheduler.loop.is_closed() and ("negotiation", pid) in scheduler.processes()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        provider._discard_automatic(batch)
        gc.collect()
    assert batch.deliveries == []
    _assert_scheduler_idle(scheduler)
    assert provider._state._core._negotiations[pid].claim is not None


@pytest.mark.parametrize("wait", ["drain_automatic", "cancel_automatic", "evict_records"])
def test_waiting_for_the_automatic_callbacks_waits_for_the_settlement_of_discarded_ones(wait: str) -> None:
    async def exercise() -> None:
        clock = Clock()
        provider = _provider(Tarpit(), clock, expired_party_grace_seconds=10)
        batch = provider.automatic_batch()
        message = _negotiation_request("n1")
        await provider.request_negotiation(message, consumer=ALICE, consumer_expires_at=EXPIRY, _automatic_batch=batch)
        provider._discard_automatic(batch)
        clock.now = EXPIRY + timedelta(seconds=10)
        if wait == "evict_records":
            assert await provider.evict_records() == 1
        else:
            await getattr(provider, wait)()
        assert_claims_held(provider._state, provider, settled=True)

    asyncio.run(exercise())


def test_a_sweep_cancelled_while_abandoning_callbacks_loses_no_settlement() -> None:
    async def exercise() -> None:
        tarpit, clock = Tarpit(), Clock()
        provider = _provider(tarpit, clock, callback_concurrency=1, expired_party_grace_seconds=10)
        for consumer_pid in ("n1", "n2", "n3"):
            await _negotiation(provider, ALICE, consumer_pid, automatic=True, tarpit=True, expires=EXPIRY)
        await _until(lambda: len(tarpit.waiting) == 1)  # n1 runs, n2 and n3 are queued
        clock.now = EXPIRY + timedelta(seconds=10)
        sweep = asyncio.ensure_future(provider.evict_records())
        await asyncio.sleep(0)  # it waits in CallbackScheduler.abandon
        sweep.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sweep
        await provider.cancel_automatic()
        assert_claims_held(provider._state, provider, settled=True)
        assert await provider.evict_records() == 3
        assert provider._state._core._negotiations == {}

    asyncio.run(exercise())


def test_the_first_token_minted_on_a_new_event_loop_belongs_to_its_new_lifetime() -> None:
    """A manual send on a new loop, before any automatic request there, already reserves under the new worker id."""
    tarpit = Tarpit()
    provider = _provider(tarpit)
    state = provider._state
    assert isinstance(state, SingleProcessMemoryStateHandler)

    async def first() -> None:
        await _negotiation(provider, ALICE, "n0", automatic=True)
        await provider.drain_automatic()

    asyncio.run(first())
    old = provider._worker

    async def second() -> None:
        manual = await _negotiation(provider, BOB, "m1", tarpit=True)
        offer = asyncio.ensure_future(provider.send_offer(manual))
        await _until(lambda: len(tarpit.waiting) == 1)
        token = state._core._negotiations[manual].pending_transition
        assert token is not None and token in provider._held_tokens and not token.startswith(f"{old}:")
        await _negotiation(provider, ALICE, "auto", automatic=True)  # the first automatic request on this loop
        assert token in provider._held_tokens and token.startswith(f"{provider._worker}:")
        assert_claims_held(state, provider)  # the manual send is still being handled
        tarpit.release_all()
        await offer
        await provider.drain_automatic()
        assert state._core._negotiations[manual].state == "OFFERED"
        assert_claims_held(state, provider, settled=True)

    asyncio.run(second())


def test_a_manual_send_on_a_second_live_event_loop_leaves_the_serving_loops_lifetime_alone() -> None:
    tarpit = Tarpit()
    provider = _provider(tarpit, callback_concurrency=1)
    state = provider._state
    assert isinstance(state, SingleProcessMemoryStateHandler)
    serving = asyncio.new_event_loop()
    thread = threading.Thread(target=serving.run_forever, daemon=True)
    thread.start()

    def on_serving[T](coroutine: Coroutine[object, object, T]) -> T:
        return asyncio.run_coroutine_threadsafe(coroutine, serving).result(20)

    async def setup() -> str:
        await _negotiation(provider, CAROL, "hold", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        await _negotiation(provider, ALICE, "queued", automatic=True)
        return await _negotiation(provider, BOB, "m1")

    try:
        manual = on_serving(setup())
        scheduler, worker = provider._callback_scheduler, provider._worker
        held = (set(provider._held_claims), set(provider._held_tokens))
        assert held[0]
        asyncio.run(provider.send_offer(manual))  # from another thread's loop, as an operator script might
        assert state._core._negotiations[manual].state == "OFFERED"
        assert (provider._callback_scheduler, provider._worker) == (scheduler, worker)
        assert (provider._held_claims, provider._held_tokens) == held
        on_serving(provider.cancel_automatic())
        assert_claims_held(state, provider, settled=True)
    finally:
        serving.call_soon_threadsafe(serving.stop)
        thread.join(10)
        serving.close()


def test_a_scheduler_replaced_on_a_new_event_loop_starts_a_new_lifetime_holding_nothing_of_the_old() -> None:
    tarpit = Tarpit()
    provider = _provider(tarpit)
    state = provider._state
    assert isinstance(state, SingleProcessMemoryStateHandler)

    async def first() -> None:
        # The loop ends with an agreement still held for its response.
        batch = provider.automatic_batch()
        await provider.request_negotiation(_negotiation_request("n1"), consumer=ALICE, _automatic_batch=batch)

    asyncio.run(first())
    old = provider._worker
    owed = {record.claim for record in state._core._negotiations.values()} - {None}
    assert owed and owed <= provider._held_claims
    provider._held_tokens.add(f"{old}:0:offer")  # as a reservation the ended loop still held

    async def second() -> None:
        await _negotiation(provider, BOB, "n2", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        assert provider._worker != old
        held = provider._held_claims | provider._held_tokens
        assert held and all(item.startswith(f"{provider._worker}:") for item in held)
        assert_claims_held(state, provider, quiescent=True)
        tarpit.release_all()
        await provider.drain_automatic()
        assert (provider._held_claims, provider._held_tokens) == (set(), set())

    asyncio.run(second())
    # What the old lifetime owed stays claimed under its unknown worker id, for recovery.
    assert all(claim.startswith(f"{old}:") for claim in owed)
    assert {record.claim for record in state._core._negotiations.values()} - {None} <= owed


class Deferring:
    """Callback sender refusing every message but a termination, which first finds no capacity ``deferrals`` times."""

    def __init__(self, deferrals: int) -> None:
        self.deferrals = deferrals
        self.types: list[str] = []

    async def __call__(self, _url: str, document: dict[str, object]) -> int:
        self.types.append(str(document["@type"]))
        if "Termination" not in self.types[-1]:
            return 500
        if self.deferrals:
            self.deferrals -= 1
            raise CallbackCapacityError("no delivery slot became free in time")
        return 204


@pytest.mark.parametrize("deferrals", [1, 1 + MAX_DEFERRALS])
def test_a_failed_step_hands_its_claim_to_the_follow_up_termination(deferrals: int) -> None:
    """The follow-up termination reserves under a new claim; a deferral keeps it and exhaustion clears it."""

    async def exercise() -> None:
        sender = Deferring(deferrals)
        provider = _provider(sender)
        state = provider._state
        reserve = state.reserve_negotiation
        reserves: list[tuple[object, object, object]] = []

        async def recorded(provider_pid: str, **kwargs: object) -> tuple[NegotiationRecord, str]:
            held = state._core._negotiations[provider_pid].claim
            reserves.append((kwargs["transition"], kwargs["claim"], held))
            return await reserve(provider_pid, **kwargs)  # type: ignore[arg-type]

        state.reserve_negotiation = recorded  # type: ignore[method-assign]
        pid = await _negotiation(provider, ALICE, automatic=True)
        await provider.drain_automatic()
        (agreement, agreement_claim, _held), *terminations = reserves
        assert agreement == "agreement" and str(agreement_claim).endswith(":agreement")
        assert len(terminations) == min(deferrals + 1, 1 + MAX_DEFERRALS)
        follow_up = terminations[0][1]
        assert str(follow_up).startswith(f"{provider._worker}:") and str(follow_up).endswith(":termination")
        # Every attempt, deferred ones included, reserves under the one claim the process still holds.
        assert terminations == [("termination", follow_up, follow_up)] * len(terminations)
        record = state._core._negotiations[pid]
        if deferrals <= MAX_DEFERRALS:
            assert (record.state, record.delivery.out_of_sync) == ("TERMINATED", False)
        else:
            assert (record.state, record.delivery.out_of_sync) == ("REQUESTED", True)
        assert_claims_held(state, provider, settled=True)

    asyncio.run(exercise())


_SETTLEMENT_CALLS = (
    "commit_negotiation",
    "fail_negotiation",
    "fail_transfer",
    "release_negotiation",
    "release_transfer",
    "disown",
)
_CLAIM_PATH_CALLS = [
    "create_negotiation",
    "receive_negotiation",
    "get_or_create_transfer_for_consumer",
    "claim_transfer_replay",
    "reserve_negotiation",
    "reserve_transfer",
    "commit_negotiation",
    "commit_transfer",
    "fail_negotiation",
    "fail_transfer",
    "release_negotiation",
    "release_transfer",
    "reserve_expired",
    "disown",
]


@pytest.mark.parametrize(
    ("call", "happened"),
    [(call, True) for call in _CLAIM_PATH_CALLS]
    + [(call, False) for call in _CLAIM_PATH_CALLS if call not in _SETTLEMENT_CALLS],
)
def test_a_cancellation_at_any_state_call_of_the_claim_paths_leaves_nothing_claimed_or_held(
    call: str, happened: bool
) -> None:
    """Every call of one state operation is cancelled, after it took effect or before; nothing is left behind.

    A call cancelled after it took effect models the multiprocess adapter,
    which completes a started call and re-raises the cancellation. Settlement
    calls are cancelled after they took effect only: one whose outcome was
    lost is left for recovery, as is what an expiry run whose reservation was
    cancelled reserved unseen: an obligation of this worker that it no longer holds.
    """

    async def exercise() -> None:
        tarpit, clock = Tarpit(), Clock()
        provider = _provider(tarpit, clock)
        state = provider._state
        operation = getattr(state, call)

        async def cancelled(*args: object, **kwargs: object) -> object:
            if happened:
                await operation(*args, **kwargs)
            raise asyncio.CancelledError

        setattr(state, call, cancelled)

        async def step(action: Awaitable[object]) -> None:
            try:
                await action
            except (asyncio.CancelledError, DspProtocolError):
                pass
            await provider.drain_automatic()
            assert_claims_held(state, provider, settled=True)

        await step(provider.request_negotiation(_negotiation_request("n1"), consumer=ALICE))
        records = list(state._core._negotiations.values())
        pid = records[0].provider_pid if records else "missing"
        verification = _message("ContractAgreementVerificationMessage", providerPid=pid, consumerPid="n1")
        await step(provider.verify_agreement(pid, verification, consumer=ALICE))
        record = state._core._negotiations.get(pid)
        agreement = "missing" if record is None or record.agreement is None else record.agreement.id
        await step(provider.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE))
        await step(provider.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE))
        failing = _message("ContractRequestMessage", consumerPid="f1", callbackAddress=FAILING, offer=OFFER)
        await step(provider.request_negotiation(failing, consumer=ALICE))
        await step(
            provider.request_transfer(
                {**_transfer_request(agreement, "t2"), "callbackAddress": FAILING}, consumer=ALICE
            )
        )
        # A send finding no capacity releases its reservation and is queued again.
        tarpit.capacity_errors = 1
        await step(provider.request_negotiation(_negotiation_request("n2"), consumer=ALICE))
        tarpit.capacity_errors = 1
        await step(provider.request_transfer(_transfer_request(agreement, "t3"), consumer=ALICE))
        await step(_negotiation(provider, BOB, "e1", expires=EXPIRY))
        clock.now = EXPIRY
        if call == "reserve_expired":
            # The run ends holding nothing: what it reserved unseen is an unheld obligation, left for recovery.
            with pytest.raises(asyncio.CancelledError):
                await provider.terminate_expired()
            await provider.drain_automatic()
            assert (provider._held_tokens, provider._held_claims) == (set(), set())
            reserved = [record for record in state._core._negotiations.values() if record.pending_transition]
            expected = [(BOB, f"{provider._worker}:")] if happened else []
            assert [(record.consumer, str(record.pending_transition)[:17]) for record in reserved] == expected
        else:
            await step(provider.terminate_expired())
        _assert_scheduler_idle(_scheduler(provider))

    asyncio.run(exercise())
