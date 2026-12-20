"""Finalized DSP agreements in an httk store: written before they are announced, voided once terminated.

Each test drives providers over real SQLite stores; a "restart" is a new
provider with a fresh state handler over a new store object on the same file.
"""

import asyncio
import json
import logging
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from httk.store import Backend, SqlStore
from starlette.testclient import TestClient
from test_dsp_admission import ALICE, BOB, EXPIRY, NOW, Clock
from test_dsp_config import PartyAuthenticator, as_party, config
from test_dsp_data_plane import SECRET, offer
from test_dsp_identity import CALLBACK, _message
from test_dsp_recovery import SHARED, _shared

from httk.serve.dsp import (
    DspAgreementEntry,
    DspAgreementRecord,
    DspProtocolError,
    DspProvider,
    DspPublicationRecord,
    JsonValue,
    SingleProcessMemoryStateHandler,
    create_dsp_app,
)
from httk.serve.dsp import provider as dsp_provider
from httk.serve.dsp._scheduler import MAX_DEFERRALS
from httk.serve.dsp.agreements import _agreement_rows, _stored_agreement
from httk.serve.dsp.models import thaw_json
from httk.serve.dsp.state import DspStateHandler

FINALIZED = "ContractNegotiationEventMessage"
NO_STORE_AT_STARTUP = (
    "the DSP provider has no agreement_store: the finalized agreements of parties that never expire are lost at a "
    "restart"
)
NO_STORE_AT_FINALIZATION = (
    "a DSP agreement of a party that never expires was finalized without an agreement_store: it is lost at a restart"
)
RETENTION = {"terminal_retention": timedelta(hours=1), "agreement_retention": timedelta(hours=1)}


@pytest.fixture(autouse=True)
def no_store_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Try a failing store again at once."""
    monkeypatch.setattr(dsp_provider, "_AGREEMENT_STORE_DELAYS", (0.0, 0.0))


def _store(path: Path) -> SqlStore:
    """Open, creating it on first use, the agreement store at ``path``."""
    return SqlStore(Backend.sqlite(str(path)), entry_records={DspAgreementEntry: DspAgreementRecord})


class Sender:
    """Callback sender acknowledging every message, but answering ``500`` to the types in ``refuse``.

    ``on_call`` sees each document first; while ``gate`` is an unset event, finalizations wait for it.
    """

    def __init__(self, *, refuse: frozenset[str] = frozenset()) -> None:
        self.refuse = refuse
        self.calls: list[dict[str, JsonValue]] = []
        self.on_call: Callable[[dict[str, JsonValue]], None] | None = None
        self.gate: asyncio.Event | None = None
        self.waiting = asyncio.Event()

    async def __call__(self, _url: str, document: dict[str, JsonValue]) -> int:
        self.calls.append(document)
        if self.on_call is not None:
            self.on_call(document)
        if self.gate is not None and document["@type"] == FINALIZED:
            self.waiting.set()
            await self.gate.wait()
        return 500 if document["@type"] in self.refuse else 204

    def types(self, provider_pid: str) -> list[str]:
        return [str(document["@type"]) for document in self.calls if document["providerPid"] == provider_pid]


def _provider(
    state: DspStateHandler,
    store: SqlStore | None,
    sender: Sender | None = None,
    clock: Clock | None = None,
    **options: object,
) -> DspProvider:
    """Build a manually progressed provider of the protected dataset over ``state`` and ``store``."""
    return DspProvider(
        config(),
        publications=(DspPublicationRecord(dataset=SECRET),),
        authenticator=PartyAuthenticator(),
        automatic_progression=False,
        callback_sender=sender or Sender(),
        utc_clock=clock or Clock(),
        state=state,
        agreement_store=store,
        **options,  # type: ignore[arg-type]
    )


def _failing_saves(store: SqlStore, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Make ``store.save`` fail while ``failing`` is set, counting the ``tries``; return those settings."""
    saves = store.save
    settings = {"failing": 1, "tries": 0}

    def save(row: object) -> int:
        settings["tries"] += 1
        if settings["failing"]:
            raise OSError("the store is down")
        return saves(row)

    monkeypatch.setattr(store, "save", save)
    return settings


async def _verified(
    provider: DspProvider, consumer_pid: str = "n1", *, automatic: bool = False, **options: object
) -> tuple[str, str]:
    """Drive a negotiation of ALICE to ``VERIFIED``; return its process and agreement identifiers.

    With ``automatic``, the verification schedules the automatic finalization.
    """
    created = await provider.request_negotiation(
        _message("ContractRequestMessage", consumerPid=consumer_pid, callbackAddress=CALLBACK, offer=offer(SECRET)),
        consumer=ALICE,
        **options,  # type: ignore[arg-type]
    )
    pid = str(created["providerPid"])
    await provider.send_agreement(pid)
    provider.automatic_progression = automatic
    try:
        await provider.verify_agreement(
            pid,
            _message("ContractAgreementVerificationMessage", providerPid=pid, consumerPid=consumer_pid),
            consumer=ALICE,
        )
    finally:
        provider.automatic_progression = False
    record = await provider._state.negotiation(pid)
    assert record.agreement is not None
    return pid, record.agreement.id


async def _finalized(provider: DspProvider, consumer_pid: str = "n1", **options: object) -> tuple[str, str]:
    """Drive a negotiation of ALICE to ``FINALIZED``; return its process and agreement identifiers."""
    pid, agreement = await _verified(provider, consumer_pid, **options)
    await provider.finalize_negotiation(pid)
    return pid, agreement


async def _terminated_after_a_failed_finalization(provider: DspProvider, consumer_pid: str = "n1") -> tuple[str, str]:
    """Finalize with a consumer refusing the finalization: the provider then terminates the negotiation."""
    pid, agreement = await _verified(provider, consumer_pid)
    with pytest.raises(DspProtocolError, match="callback delivery failed"):
        await provider.finalize_negotiation(pid)
    assert (await provider._state.negotiation(pid)).state == "TERMINATED"
    return pid, agreement


def _transfer_request(agreement: str, consumer_pid: str) -> dict[str, object]:
    return _message(
        "TransferRequestMessage",
        consumerPid=consumer_pid,
        callbackAddress=CALLBACK,
        agreementId=agreement,
        format=SECRET.file_format,
    )


def _rows(store: SqlStore, agreement: str) -> list[DspAgreementRecord]:
    return list(_agreement_rows(store, agreement))


async def _validity(provider: DspProvider, agreement: str, consumer: str = ALICE) -> bool | None:
    """Return whether a never-expiring party's agreement is valid, or ``None`` when the party has no such agreement."""
    found = await provider._agreement(consumer, agreement, None)
    return None if found is None else found[1]


async def _attempt_finalization(provider: DspProvider, pid: str) -> str:
    """Reserve the finalization of a verified negotiation, as a provider storing agreements; return the token."""
    await provider._lifetime()
    token = provider._mint("finalized")
    await provider._state.reserve_negotiation(
        pid, expected_states=frozenset({"VERIFIED"}), transition="finalized", token=token, durable=True
    )
    return token


def _started_credential(sender: Sender, provider_pid: str) -> str:
    """Return the data credential the last start of a transfer carried."""
    start = [document for document in sender.calls if document["providerPid"] == provider_pid][-1]
    assert start["@type"] == "TransferStartMessage"
    address = start["dataAddress"]
    assert isinstance(address, dict)
    properties = address["endpointProperties"]
    assert isinstance(properties, list)
    (credential,) = [item["value"] for item in properties if isinstance(item, dict) and item["name"] == "authorization"]
    assert isinstance(credential, str)
    return credential


def test_a_finalized_agreement_is_stored_before_its_finalization_is_announced(tmp_path: Path) -> None:
    store = _store(tmp_path / "agreements.sqlite")
    sender = Sender()
    seen: list[int] = []

    def on_call(document: dict[str, JsonValue]) -> None:
        if document["@type"] == FINALIZED:
            record = provider._state._core._negotiations[str(document["providerPid"])]  # type: ignore[attr-defined]
            assert record.agreement is not None
            seen.append(len(_rows(store, record.agreement.id)))

    sender.on_call = on_call
    provider = _provider(SingleProcessMemoryStateHandler(), store, sender)
    pid, agreement = asyncio.run(_finalized(provider))
    assert seen == [1]
    record = provider._state._core._negotiations[pid]  # type: ignore[attr-defined]
    assert record.state == "FINALIZED" and record.agreement is not None
    (row,) = _rows(store, agreement)
    policy = thaw_json(record.agreement.policy)
    assert row == DspAgreementRecord(
        agreement_id=agreement,
        policy_json=json.dumps(policy, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
        target=SECRET.dataset.id,
        assigner=config().participant_id,
        assignee=ALICE,
        timestamp=NOW,
        provider_pid=pid,
        consumer_pid="n1",
        void=False,
    )
    assert json.loads(row.policy_json) == policy
    assert _stored_agreement(row) == record.agreement


def test_an_expiring_partys_agreement_is_never_stored(tmp_path: Path) -> None:
    store = _store(tmp_path / "agreements.sqlite")
    provider = _provider(SingleProcessMemoryStateHandler(), store)
    pid, agreement = asyncio.run(_finalized(provider, consumer_expires_at=EXPIRY))
    assert _rows(store, agreement) == []
    record = provider._state._core._negotiations[pid]  # type: ignore[attr-defined]
    assert (record.finalization_attempted, record.agreement_durable) == (True, False)


def test_without_a_store_the_provider_warns_once_at_startup_and_once_at_its_first_finalization(
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = _provider(SingleProcessMemoryStateHandler(), None)

    async def exercise() -> None:
        await provider._open_state()
        await provider._open_state()
        await _finalized(provider, "expiring", consumer_expires_at=EXPIRY)
        assert [record.getMessage() for record in caplog.records] == [NO_STORE_AT_STARTUP]
        await _finalized(provider, "n1")
        await _finalized(provider, "n2")

    with caplog.at_level(logging.WARNING, logger="httk.serve.dsp"):
        asyncio.run(exercise())
    assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
        (logging.WARNING, NO_STORE_AT_STARTUP),
        (logging.WARNING, NO_STORE_AT_FINALIZATION),
    ]


def test_a_store_failure_defers_the_finalization_and_never_fails_the_consumer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = _store(tmp_path / "agreements.sqlite")
    sender = Sender()
    provider = _provider(SingleProcessMemoryStateHandler(), store, sender)
    saves = _failing_saves(store, monkeypatch)

    async def automatic() -> tuple[str, str]:
        """Verify with automatic progression: the finalization defers as for no capacity, then is given up."""
        verified = await _verified(provider, automatic=True)
        await provider.drain_automatic()
        return verified

    with caplog.at_level(logging.WARNING, logger="httk.serve.dsp.provider"):
        pid, agreement = asyncio.run(automatic())
    assert saves["tries"] == 3 * (1 + MAX_DEFERRALS)
    record = provider._state._core._negotiations[pid]  # type: ignore[attr-defined]
    assert (record.state, record.claim, record.pending_transition) == ("VERIFIED", None, None)
    assert not record.delivery.out_of_sync and record.finalization_attempted
    assert FINALIZED not in sender.types(pid)
    assert "ContractNegotiationTerminationMessage" not in sender.types(pid)
    errors = [item.getMessage() for item in caplog.records if item.levelno == logging.ERROR]
    assert len(errors) == 1 + 1 + MAX_DEFERRALS
    assert errors[-1].startswith("automatic DSP finalization was not delivered: its agreement could not be stored")
    assert _rows(store, agreement) == []

    # A manual finalization defers too, answering 503; once the store is back, a later one succeeds.
    with pytest.raises(DspProtocolError) as deferred:
        asyncio.run(provider.finalize_negotiation(pid))
    assert (deferred.value.status_code, deferred.value.code) == (503, "agreement-store-unavailable")
    saves["failing"] = 0
    asyncio.run(provider.finalize_negotiation(pid))
    assert provider._state._core._negotiations[pid].state == "FINALIZED"  # type: ignore[attr-defined]
    assert len(_rows(store, agreement)) == 1


@pytest.mark.parametrize("kind", SHARED)
def test_a_stored_agreement_outlives_a_restart_and_a_voided_one_does_not(tmp_path: Path, kind: str) -> None:
    path = tmp_path / "agreements.sqlite"
    store = _store(path)
    sender = Sender()
    before = _provider(_shared(kind), store, sender)

    async def first_life() -> tuple[str, str, str]:
        _pid, valid = await _finalized(before, "n1")
        sender.refuse = frozenset({FINALIZED})
        _pid, voided = await _terminated_after_a_failed_finalization(before, "n2")
        assert await before._write_voids() == 1
        # The void of n3 is not written before the restart.
        _pid, unvoided = await _terminated_after_a_failed_finalization(before, "n3")
        return valid, voided, unvoided

    valid, voided, unvoided = asyncio.run(first_life())
    assert [row.void for row in _rows(store, voided)] == [False, True]

    after_sender = Sender()
    after = _provider(_shared(kind), _store(path), after_sender)

    async def second_life() -> None:
        assert await after._state.agreement(ALICE, valid) is None
        found = await after._agreement(ALICE, valid, None)
        assert found is not None and found[0].id == valid and found[0].assignee == ALICE and found[1]
        assert await _validity(after, voided) is False
        # The accepted residue: a termination whose void was not written before the restart is still honoured.
        assert await _validity(after, unvoided) is True
        # Another party, or a party that expires (whose agreements are never stored), finds no such agreement.
        assert await _validity(after, valid, BOB) is None
        assert await after._agreement(ALICE, valid, EXPIRY) is None
        created = await after.request_transfer(_transfer_request(valid, "t1"), consumer=ALICE)
        transfer = str(created["providerPid"])
        await after.start_transfer(transfer)
        credential = _started_credential(after_sender, transfer)
        assert await after.authorize_data_access(credential, SECRET.dataset.id) is not None
        # A consumer's resume after a suspension, decided by the store too.
        pids = {"providerPid": transfer, "consumerPid": "t1"}
        await after.receive_transfer_suspension(transfer, _message("TransferSuspensionMessage", **pids), consumer=ALICE)
        await after.resume_transfer(transfer, _message("TransferStartMessage", **pids), consumer=ALICE)
        assert (await after._state.transfer(transfer)).state == "STARTED"
        with pytest.raises(DspProtocolError) as refused:
            await after.request_transfer(_transfer_request(voided, "t2"), consumer=ALICE)
        assert refused.value.code == "invalid-agreement"
        with pytest.raises(DspProtocolError) as unknown:
            await after.request_transfer(_transfer_request(valid, "t3"), consumer=BOB)
        assert unknown.value.status_code == 404

    asyncio.run(second_life())


@pytest.mark.parametrize("kind", SHARED)
def test_a_termination_owed_after_recovery_voids_the_stored_agreement(tmp_path: Path, kind: str) -> None:
    """A worker dies holding a finalization it stored but never announced: its successor terminates and voids it."""
    store = _store(tmp_path / "agreements.sqlite")
    state = _shared(kind)
    lost_sender, survivor_sender = Sender(), Sender()
    lost = _provider(state, store, lost_sender)
    survivor = _provider(state, store, survivor_sender)

    async def exercise() -> None:
        pid, agreement = await _verified(lost)
        lost_sender.gate = asyncio.Event()
        finalizing = asyncio.ensure_future(lost.finalize_negotiation(pid))
        await lost_sender.waiting.wait()
        assert len(_rows(store, agreement)) == 1
        await state.retire(lost._worker)
        assert await survivor._recover_orphans() == 1
        await survivor.drain_automatic()
        record = await state.negotiation(pid)
        assert (record.state, record.void_due) == ("TERMINATED", True)
        assert survivor_sender.types(pid) == ["ContractNegotiationTerminationMessage"]
        assert await survivor._write_voids() == 1
        assert await survivor._write_voids() == 0
        assert [row.void for row in _rows(store, agreement)] == [False, True]
        finalizing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await finalizing
        assert (await state.negotiation(pid)).state == "TERMINATED"

    asyncio.run(exercise())


def test_eviction_waits_for_the_void_and_a_late_save_never_resurrects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = _store(tmp_path / "agreements.sqlite")
    clock = Clock()
    provider = _provider(SingleProcessMemoryStateHandler(), store, Sender(refuse=frozenset({FINALIZED})), clock)
    saves = store.save
    failing = True

    def save(row: object) -> int:
        if failing:
            raise OSError("the store is down")
        return saves(row)

    async def exercise() -> None:
        nonlocal failing
        _pid, agreement = await _terminated_after_a_failed_finalization(provider)
        (row,) = _rows(store, agreement)
        clock.now = NOW + timedelta(days=365)
        monkeypatch.setattr(store, "save", save)
        with caplog.at_level(logging.ERROR, logger="httk.serve.dsp.provider"):
            assert await provider._write_voids() == 0
        assert caplog.records[-1].getMessage().startswith("writing the void of a terminated DSP agreement failed")
        # The negotiation whose void is due is kept, so that its void is written by a later sweep.
        assert await provider.evict_records() == 0
        assert await _validity(provider, agreement) is False
        failing = False
        assert await provider._write_voids() == 1
        assert await provider.evict_records() == 1
        assert await provider._state.agreement(ALICE, agreement) is None
        assert await _validity(provider, agreement) is False
        # A late or duplicate save of the agreement: void dominates.
        store.save(row)
        assert sorted(item.void for item in _rows(store, agreement)) == [False, True]
        assert await _validity(provider, agreement) is False

    asyncio.run(exercise())


def test_a_void_written_before_any_save_still_dominates_a_late_save(tmp_path: Path) -> None:
    """The agreement's save failed for good, the negotiation was then terminated, and a late save lands afterwards."""
    path = tmp_path / "agreements.sqlite"
    store = _store(path)
    provider = _provider(SingleProcessMemoryStateHandler(), store)

    async def exercise() -> None:
        pid, agreement = await _verified(provider)
        await provider._state.release_negotiation(pid, await _attempt_finalization(provider, pid))
        await provider.terminate_negotiation(pid)
        assert await provider._write_voids() == 1
        (void,) = _rows(store, agreement)
        assert void.void
        store.save(replace(void, void=False))
        assert [item.void for item in _rows(store, agreement)] == [True, False]
        # After a restart the store decides, and the void dominates the later row.
        assert await _validity(_provider(SingleProcessMemoryStateHandler(), _store(path)), agreement) is False

    asyncio.run(exercise())


def test_concurrent_saves_of_one_agreement_by_two_workers_keep_one_valid_agreement(tmp_path: Path) -> None:
    """Two workers over one handler, each with its own store object on one file, save and then void at once."""
    path = tmp_path / "agreements.sqlite"
    _store(path)  # created before the workers open it
    state = SingleProcessMemoryStateHandler()
    first, second = _provider(state, _store(path)), _provider(state, _store(path))

    async def exercise() -> None:
        pid, agreement = await _verified(first)
        token = await _attempt_finalization(first, pid)
        record = await state.negotiation(pid)
        assert await asyncio.gather(first._store_agreement(record), second._store_agreement(record)) == [True, True]
        await state.release_negotiation(pid, token)
        (row,) = _rows(_store(path), agreement)
        assert not row.void
        assert await _validity(_provider(SingleProcessMemoryStateHandler(), _store(path)), agreement) is True
        assert await _validity(second, agreement, BOB) is None
        await first.terminate_negotiation(pid)
        assert await state.evict_retained(NOW + timedelta(days=365), **RETENTION) == 0
        written = await asyncio.gather(first._write_voids(), second._write_voids())
        assert sum(written) >= 1
        assert await state.voids_due() == ()
        assert await state.evict_retained(NOW + timedelta(days=365), **RETENTION) == 1
        assert await _validity(second, agreement) is False
        # Late duplicate saves of both workers resurrect nothing.
        assert await asyncio.gather(first._store_agreement(record), second._store_agreement(record)) == [True, True]
        assert await _validity(first, agreement) is False
        assert any(row.void for row in _rows(_store(path), agreement))

    asyncio.run(exercise())


def test_a_cancelled_finalization_completes_its_started_save_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path / "agreements.sqlite")
    sender = Sender()
    provider = _provider(SingleProcessMemoryStateHandler(), store, sender)
    started, release = threading.Event(), threading.Event()

    saves = store.save

    def save(row: DspAgreementRecord) -> int:
        started.set()
        release.wait(10)
        return saves(row)

    monkeypatch.setattr(store, "save", save)

    async def exercise() -> None:
        pid, agreement = await _verified(provider)
        finalizing = asyncio.ensure_future(provider.finalize_negotiation(pid))
        deadline = time.monotonic() + 10
        while not started.is_set():
            assert time.monotonic() < deadline
            await asyncio.sleep(0.001)
        finalizing.cancel()
        for _round in range(20):
            await asyncio.sleep(0)
        assert not finalizing.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await finalizing
        assert len(_rows(store, agreement)) == 1
        record = await provider._state.negotiation(pid)
        assert (record.state, record.pending_transition, record.finalization_attempted) == ("VERIFIED", None, True)
        assert FINALIZED not in sender.types(pid)

    asyncio.run(exercise())


def test_a_started_store_call_completes_before_the_teardown_of_asyncio_run_cancels_it() -> None:
    """``asyncio.run`` cancels the tasks left at its end: a started store call still completes before that is raised."""
    started, outcome = threading.Event(), []

    def save() -> None:
        started.set()
        time.sleep(0.2)
        outcome.append("saved")

    async def saving() -> None:
        try:
            await dsp_provider._in_thread(save)
        except asyncio.CancelledError:
            outcome.append("cancelled")
            raise

    async def leave_it() -> None:
        asyncio.ensure_future(saving())
        while not started.is_set():
            await asyncio.sleep(0.001)

    asyncio.run(leave_it())
    assert outcome == ["saved", "cancelled"]


def test_the_agreement_store_must_hold_the_agreement_family_of_an_authenticated_provider(tmp_path: Path) -> None:
    publications = (DspPublicationRecord(dataset=SECRET),)
    store = _store(tmp_path / "agreements.sqlite")
    with pytest.raises(TypeError, match="writable EntryStore"):
        _provider(SingleProcessMemoryStateHandler(), object())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="not configured with DspAgreementEntry"):
        _provider(SingleProcessMemoryStateHandler(), SqlStore(Backend.sqlite(), entry_records={}))
    with pytest.raises(ValueError, match="requires an authenticator"):
        DspProvider(config(), publications=publications, agreement_store=store)


@pytest.mark.parametrize("kind", SHARED)
def test_a_finalization_cancelled_at_shutdown_while_the_store_fails_is_finalized_by_recovery(
    tmp_path: Path, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing was sent, so the shutdown leaves the claim, not the reservation: the survivor finalizes, never terminates."""
    monkeypatch.setattr(dsp_provider, "_AGREEMENT_STORE_DELAYS", (30.0, 30.0))
    store = _store(tmp_path / "agreements.sqlite")
    state = _shared(kind)
    survivor_sender = Sender()
    lost = _provider(state, store, shutdown_drain=timedelta(0))
    survivor = _provider(state, store, survivor_sender)
    saves = _failing_saves(store, monkeypatch)

    async def exercise() -> None:
        pid, agreement = await _verified(lost, automatic=True)
        deadline = time.monotonic() + 10
        while not saves["tries"] or (await state.negotiation(pid)).pending_transition is None:
            assert time.monotonic() < deadline
            await asyncio.sleep(0.001)
        await lost._shut_down()
        record = await state.negotiation(pid)
        assert (record.state, record.pending_transition, record.delivery.out_of_sync) == ("VERIFIED", None, False)
        assert record.claim is not None
        saves["failing"] = 0
        assert await survivor._recover_orphans() == 1
        await survivor.drain_automatic()
        assert (await state.negotiation(pid)).state == "FINALIZED"
        assert survivor_sender.types(pid) == [FINALIZED]
        assert [row.void for row in _rows(store, agreement)] == [False]

    asyncio.run(exercise())


def test_a_failing_store_read_refuses_a_request_retryably_and_defers_an_automatic_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "agreements.sqlite"
    _pid, agreement = asyncio.run(_finalized(_provider(SingleProcessMemoryStateHandler(), _store(path)), "n1"))
    sender = Sender()
    after = _provider(SingleProcessMemoryStateHandler(), _store(path), sender)
    reads = _agreement_rows
    failures: list[bool] = []

    def rows(store: SqlStore, agreement_id: str) -> tuple[DspAgreementRecord, ...]:
        if failures and failures.pop(0):
            raise OSError("the store is down")
        return reads(store, agreement_id)

    monkeypatch.setattr(dsp_provider, "_agreement_rows", rows)

    async def exercise() -> None:
        failures.append(True)
        with pytest.raises(DspProtocolError) as refused:
            await after.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)
        assert (refused.value.status_code, refused.value.code) == (429, "service-unavailable")
        # The request reads the store; its automatic start then finds it down for five reads: three
        # tries in all before it is queued again, and two more before it reads the store again.
        failures.extend((False, True, True, True, True, True))
        after.automatic_progression = True
        created = await after.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)
        await after.drain_automatic()
        transfer = str(created["providerPid"])
        assert failures == []
        assert (await after._state.transfer(transfer)).state == "STARTED"
        assert sender.types(transfer) == ["TransferStartMessage"]
        # A store down for good: the start is given up once its deferrals are used up.
        failures.extend((False, *[True] * (3 * (1 + MAX_DEFERRALS))))
        given_up = await after.request_transfer(_transfer_request(agreement, "t2"), consumer=ALICE)
        with caplog.at_level(logging.ERROR, logger="httk.serve.dsp.provider"):
            await after.drain_automatic()
        lost = str(given_up["providerPid"])
        assert failures == []
        assert (await after._state.transfer(lost)).state == "REQUESTED"
        assert sender.types(lost) == []
        assert caplog.records[-1].getMessage() == (
            "automatic DSP transfer start was not delivered: its agreement could not be read from the agreement "
            f"store; providerPid={lost!r} consumerPid='t2'"
        )

    asyncio.run(exercise())


def test_one_sweep_tick_writes_the_void_due_and_then_evicts_its_negotiation(tmp_path: Path) -> None:
    path = tmp_path / "agreements.sqlite"
    clock = Clock()
    provider = _provider(
        SingleProcessMemoryStateHandler(),
        _store(path),
        Sender(refuse=frozenset({FINALIZED})),
        clock,
        expiry_sweep_interval=timedelta(milliseconds=5),
    )
    evictions: list[int] = []
    evict = provider.evict_records

    async def counted() -> int:
        evictions.append(await evict())
        return evictions[-1]

    provider.evict_records = counted  # type: ignore[method-assign]

    async def exercise() -> None:
        pid, agreement = await _terminated_after_a_failed_finalization(provider)
        clock.now = NOW + timedelta(days=365)
        sweep = asyncio.ensure_future(provider.sweep_expired())
        deadline = time.monotonic() + 10
        while not evictions:
            assert time.monotonic() < deadline
            await asyncio.sleep(0.001)
        sweep.cancel()
        with suppress(asyncio.CancelledError):
            await sweep
        assert evictions[0] == 1  # the first tick's eviction found the void written
        assert pid not in provider._state._core._negotiations  # type: ignore[attr-defined]
        assert [row.void for row in _rows(_store(path), agreement)] == [False, True]
        assert await _validity(provider, agreement) is False

    asyncio.run(exercise())


def test_a_graceful_shutdown_writes_the_voids_due(tmp_path: Path) -> None:
    path = tmp_path / "agreements.sqlite"
    provider = _provider(SingleProcessMemoryStateHandler(), _store(path), Sender(refuse=frozenset({FINALIZED})))

    async def exercise() -> None:
        pid, agreement = await _terminated_after_a_failed_finalization(provider)
        await provider._shut_down()
        assert not (await provider._state.negotiation(pid)).void_due
        assert [row.void for row in _rows(_store(path), agreement)] == [False, True]

    asyncio.run(exercise())


def test_a_void_pass_stops_at_the_first_failing_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = _store(tmp_path / "agreements.sqlite")
    provider = _provider(SingleProcessMemoryStateHandler(), store, Sender(refuse=frozenset({FINALIZED})))

    async def exercise() -> None:
        await _terminated_after_a_failed_finalization(provider, "n1")
        await _terminated_after_a_failed_finalization(provider, "n2")
        assert len(await provider._state.voids_due()) == 2
        saves = _failing_saves(store, monkeypatch)
        for passes in (1, 2):
            with caplog.at_level(logging.ERROR, logger="httk.serve.dsp.provider"):
                assert await provider._write_voids() == 0
            assert saves["tries"] == passes
            assert [item.levelno for item in caplog.records].count(logging.ERROR) == passes
        saves["failing"] = 0
        assert await provider._write_voids() == 2

    asyncio.run(exercise())


def test_over_http_a_failing_store_read_answers_429_with_retry_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transfer request and a resume, decided by the store after a restart, while the store cannot be read."""
    path = tmp_path / "agreements.sqlite"
    _pid, agreement = asyncio.run(_finalized(_provider(SingleProcessMemoryStateHandler(), _store(path)), "n1"))
    after = _provider(SingleProcessMemoryStateHandler(), _store(path))
    reads = _agreement_rows
    down = False

    def rows(store: SqlStore, agreement_id: str) -> tuple[DspAgreementRecord, ...]:
        if down:
            raise OSError("the store is down")
        return reads(store, agreement_id)

    monkeypatch.setattr(dsp_provider, "_agreement_rows", rows)
    with TestClient(create_dsp_app(after), base_url="https://provider.example") as client:
        portal = client.portal
        assert portal is not None

        async def suspended() -> str:
            created = await after.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)
            transfer = str(created["providerPid"])
            await after.start_transfer(transfer)
            pids = {"providerPid": transfer, "consumerPid": "t1"}
            await after.receive_transfer_suspension(
                transfer, _message("TransferSuspensionMessage", **pids), consumer=ALICE
            )
            return transfer

        transfer = portal.call(suspended)
        down = True
        requested = client.post(
            "/2025-1/transfers/request", json=_transfer_request(agreement, "t2"), headers=as_party("alice")
        )
        resumed = client.post(
            f"/2025-1/transfers/{transfer}/start",
            json=_message("TransferStartMessage", providerPid=transfer, consumerPid="t1"),
            headers=as_party("alice"),
        )
    for response in (requested, resumed):
        assert response.status_code == 429, response.text
        assert response.headers["Retry-After"] == "30"
        assert response.json()["code"] == "service-unavailable"
    assert asyncio.run(after._state.transfer(transfer)).state == "SUSPENDED"


def test_a_shutdown_writes_the_voids_due_even_when_an_unreachable_callback_uses_up_the_drain(tmp_path: Path) -> None:
    path = tmp_path / "agreements.sqlite"
    sender = Sender(refuse=frozenset({FINALIZED}))
    provider = _provider(
        SingleProcessMemoryStateHandler(), _store(path), sender, shutdown_drain=timedelta(milliseconds=100)
    )

    async def exercise() -> None:
        pid, agreement = await _terminated_after_a_failed_finalization(provider, "n1")
        sender.gate = asyncio.Event()  # never set: the next finalization blocks past the drain
        blocked, _agreement = await _verified(provider, "n2", automatic=True)
        await asyncio.wait_for(sender.waiting.wait(), 10)
        started = time.monotonic()
        await provider._shut_down()
        assert time.monotonic() - started < 5
        assert not (await provider._state.negotiation(pid)).void_due
        assert [row.void for row in _rows(_store(path), agreement)] == [False, True]
        assert (await provider._state.negotiation(blocked)).state == "VERIFIED"

    asyncio.run(exercise())


def test_a_shutdown_writes_a_void_that_falls_due_during_its_drain(tmp_path: Path) -> None:
    path = tmp_path / "agreements.sqlite"
    sender = Sender(refuse=frozenset({FINALIZED}))
    sender.gate = asyncio.Event()
    provider = _provider(SingleProcessMemoryStateHandler(), _store(path), sender)

    async def exercise() -> None:
        assert sender.gate is not None
        pid, agreement = await _verified(provider, automatic=True)
        await asyncio.wait_for(sender.waiting.wait(), 10)
        assert await provider._state.voids_due() == ()
        # The refused finalization is answered once the drain has begun; the provider then terminates.
        asyncio.get_running_loop().call_later(0.05, sender.gate.set)
        await provider._shut_down()
        record = await provider._state.negotiation(pid)
        assert (record.state, record.void_due) == ("TERMINATED", False)
        assert [row.void for row in _rows(_store(path), agreement)] == [False, True]

    asyncio.run(exercise())
