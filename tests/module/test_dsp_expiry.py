"""Provider-side termination of processes whose consumer's authentication has expired."""

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta

import pytest
from starlette.testclient import TestClient
from test_dsp_config import PartyAuthenticator, as_party, config, party
from test_dsp_identity import ALICE, CALLBACK, ONE, _message, _negotiation_request, _transfer_request
from test_dsp_state import assert_claims_held

from httk.serve.dsp import (
    DspProtocolError,
    DspProvider,
    DspPublicationRecord,
    JsonValue,
    SingleProcessMemoryStateHandler,
    create_dsp_app,
)
from httk.serve.dsp.multiprocess import _ConnectionLost

BOB, CAROL = party("bob"), party("carol")
EXPIRY = datetime(2026, 12, 2, tzinfo=UTC)
REASON = ["the consumer's authorization expired"]


class Sender:
    """Callback sender counting concurrent deliveries; ``hold`` makes them wait, ``status`` is answered."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.status = 204
        self.hold: asyncio.Event | None = None
        self.active = 0
        self.peak = 0

    async def __call__(self, url: str, document: dict[str, object]) -> int:
        self.calls.append((url, document))
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            if self.hold is not None:
                await self.hold.wait()
        finally:
            self.active -= 1
        return self.status

    def terminations(self) -> list[tuple[str, dict[str, object]]]:
        return [(url, document) for url, document in self.calls if "Termination" in str(document["@type"])]


class Clock:
    def __init__(self) -> None:
        self.now = EXPIRY - timedelta(hours=1)

    def __call__(self) -> datetime:
        return self.now


def _provider(sender: Sender, clock: Clock, **changes: object) -> DspProvider:
    values: dict[str, object] = {
        "publications": (DspPublicationRecord(dataset=ONE),),
        "authenticator": PartyAuthenticator(),
        "state": SingleProcessMemoryStateHandler(),
        "automatic_progression": False,
        "callback_sender": sender,
        "utc_clock": clock,
    }
    values.update(changes)
    return DspProvider(config(), **values)  # type: ignore[arg-type]


async def _negotiation(
    provider: DspProvider, consumer_pid: str = "c1", consumer: str = ALICE, expires: datetime | None = EXPIRY
) -> str:
    created = await provider.request_negotiation(
        _negotiation_request(consumer_pid), consumer=consumer, consumer_expires_at=expires
    )
    return str(created["providerPid"])


async def _finalized(provider: DspProvider, consumer_pid: str) -> tuple[str, str]:
    pid = await _negotiation(provider, consumer_pid)
    await provider.send_agreement(pid)
    await provider.verify_agreement(
        pid,
        _message("ContractAgreementVerificationMessage", providerPid=pid, consumerPid=consumer_pid),
        consumer=ALICE,
    )
    await provider.finalize_negotiation(pid)
    record = await provider._state.negotiation(pid)
    assert record.agreement is not None
    return pid, record.agreement.id


async def _transfer(provider: DspProvider, agreement: str, consumer_pid: str) -> str:
    created = await provider.request_transfer(
        _transfer_request(agreement, consumer_pid), consumer=ALICE, consumer_expires_at=EXPIRY
    )
    return str(created["providerPid"])


def test_expired_open_processes_are_terminated_and_the_consumer_is_told() -> None:
    async def exercise() -> None:
        sender, clock = Sender(), Clock()
        provider = _provider(sender, clock)
        requested = await _negotiation(provider, "requested")
        agreed = await _negotiation(provider, "agreed")
        await provider.send_agreement(agreed)
        finalized, agreement = await _finalized(provider, "finalized")
        transfer_requested = await _transfer(provider, agreement, "t-requested")
        transfer_started = await _transfer(provider, agreement, "t-started")
        await provider.start_transfer(transfer_started)
        transfer_suspended = await _transfer(provider, agreement, "t-suspended")
        await provider.start_transfer(transfer_suspended)
        await provider.suspend_transfer(transfer_suspended)
        unexpired = await _negotiation(provider, "unexpired", BOB, EXPIRY + timedelta(seconds=1))
        never = await _negotiation(provider, "never", CAROL, None)

        clock.now = EXPIRY - timedelta(microseconds=1)
        assert await provider.terminate_expired() == 0
        await provider.drain_automatic()
        assert sender.terminations() == []

        clock.now = EXPIRY
        assert await provider.terminate_expired() == 5
        await provider.drain_automatic()
        expected = {
            (f"{CALLBACK}/negotiations/{consumer_pid}/termination", pid, consumer_pid)
            for pid, consumer_pid in ((requested, "requested"), (agreed, "agreed"))
        } | {
            (f"{CALLBACK}/transfers/{consumer_pid}/termination", pid, consumer_pid)
            for pid, consumer_pid in (
                (transfer_requested, "t-requested"),
                (transfer_started, "t-started"),
                (transfer_suspended, "t-suspended"),
            )
        }
        terminations = sender.terminations()
        assert len(terminations) == 5
        assert {(url, document["providerPid"], document["consumerPid"]) for url, document in terminations} == expected
        for _url, document in terminations:
            assert (document["code"], document["reason"]) == ("authorization-expired", REASON)
        state = provider._state
        for pid in (requested, agreed):
            record = await state.negotiation(pid)
            assert (record.state, record.delivery.out_of_sync, record.pending_transition) == ("TERMINATED", False, None)
        for pid in (transfer_requested, transfer_started, transfer_suspended):
            record = await state.transfer(pid)
            assert (record.state, record.delivery.out_of_sync, record.pending_transition) == ("TERMINATED", False, None)
        kept = await state.negotiation(finalized)
        assert kept.state == "FINALIZED"
        assert kept.agreement is not None and kept.agreement.id == agreement
        assert await state.agreement(ALICE, agreement) == (kept.agreement, True)
        assert (await state.negotiation(unexpired)).state == "REQUESTED"
        assert (await state.negotiation(never)).state == "REQUESTED"

        sent = len(sender.calls)
        clock.now = EXPIRY + timedelta(days=365)
        assert await provider.terminate_expired() == 1  # only bob's has expired since
        await provider.drain_automatic()
        assert [document["providerPid"] for _url, document in sender.calls[sent:]] == [unexpired]
        assert (await state.negotiation(never)).state == "REQUESTED"

    asyncio.run(exercise())


@pytest.mark.parametrize("kind", ["negotiation", "transfer"])
@pytest.mark.parametrize("failure", ["failed", "cancelled"])
def test_an_undelivered_expiry_termination_still_terminates_out_of_sync(
    kind: str, failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def exercise() -> None:
        sender, clock = Sender(), Clock()
        provider = _provider(sender, clock)
        if kind == "negotiation":
            pid = await _negotiation(provider, "c1")
            read = provider._state.negotiation
        else:
            _finalized_pid, agreement = await _finalized(provider, "c1")
            pid = await _transfer(provider, agreement, "t1")
            read = provider._state.transfer
        clock.now = EXPIRY
        if failure == "failed":
            sender.status = 500
            assert await provider.terminate_expired() == 1
            await provider.drain_automatic()
            assert [document["providerPid"] for _url, document in sender.terminations()] == [pid] * 2  # both attempts
            expected_error = "callback returned HTTP 500"
        else:
            sender.hold = asyncio.Event()
            assert await provider.terminate_expired() == 1
            while not sender.terminations():
                await asyncio.sleep(0)
            await provider.cancel_automatic()
            expected_error = "callback delivery was cancelled"
        record = await read(pid)
        assert (record.state, record.pending_transition) == ("TERMINATED", None)
        assert record.delivery.out_of_sync
        assert record.delivery.last_error == expected_error
        sent = len(sender.calls)
        assert await provider.terminate_expired() == 0
        await provider.drain_automatic()
        assert len(sender.calls) == sent
        assert_claims_held(provider._state, provider, settled=True)
        if failure == "failed":
            (warning,) = [item for item in caplog.records if item.levelno >= logging.WARNING]
            assert warning.levelno == logging.WARNING
            assert pid in warning.getMessage()
            assert "terminated for expiry but the consumer was not notified (out of sync)" in warning.getMessage()

    with caplog.at_level(logging.INFO, logger="httk.serve.dsp.provider"):
        asyncio.run(exercise())


def test_an_expired_process_is_reserved_before_terminate_expired_returns(caplog: pytest.LogCaptureFixture) -> None:
    """The scan and the reservation are one step, so no consumer transition can slip in before the termination."""

    async def exercise() -> None:
        sender, clock = Sender(), Clock()
        provider = _provider(sender, clock)
        pid = await _negotiation(provider)
        clock.now = EXPIRY
        assert await provider.terminate_expired() == 1
        assert (await provider._state.negotiation(pid)).pending_transition is not None
        with pytest.raises(DspProtocolError) as refused:
            await provider.receive_negotiation_termination(
                pid,
                _message("ContractNegotiationTerminationMessage", providerPid=pid, consumerPid="c1"),
                consumer=ALICE,
            )
        # It waited for the expiry termination, and then its party is expired.
        assert (refused.value.status_code, refused.value.code) == (401, "authorization-expired")
        await provider.drain_automatic()
        assert [document["providerPid"] for _url, document in sender.terminations()] == [pid]
        record = await provider._state.negotiation(pid)
        assert (record.state, record.pending_transition, record.delivery.out_of_sync) == ("TERMINATED", None, False)

    with caplog.at_level(logging.INFO, logger="httk.serve.dsp.provider"):
        asyncio.run(exercise())
    assert caplog.records == []


def test_an_expired_process_with_a_callback_in_flight_waits_for_a_later_run() -> None:
    async def exercise() -> None:
        sender, clock = Sender(), Clock()
        provider = _provider(sender, clock)
        pid = await _negotiation(provider)
        state = provider._state
        _record, token = await state.reserve_negotiation(
            pid, expected_states=frozenset({"REQUESTED"}), transition="offer", token=await provider._token("offer")
        )
        clock.now = EXPIRY
        assert await provider.terminate_expired() == 0
        await provider.drain_automatic()
        assert sender.terminations() == []
        await state.fail_negotiation(pid, token, detail="lost", retries=1)
        assert await provider.terminate_expired() == 1
        await provider.drain_automatic()
        assert [document["providerPid"] for _url, document in sender.terminations()] == [pid]
        record = await state.negotiation(pid)
        assert (record.state, record.delivery.out_of_sync) == ("TERMINATED", False)

    asyncio.run(exercise())


def test_expired_processes_stop_at_once_and_terminations_hold_at_most_half_the_callback_slots() -> None:
    """Reservations precede the scheduler's slots, so a waiting process refuses consumer transitions meanwhile.

    A consumer transition waits for the termination, and its party is refused as expired after its first pause.

    Expiry terminations are background deliveries: of 8 slots they hold at most 4.
    """

    async def exercise() -> None:
        sender, clock = Sender(), Clock()
        provider = _provider(sender, clock, limits={"callback_concurrency": 8})
        pids = [await _negotiation(provider, f"c{index}") for index in range(6)]
        sender.hold = asyncio.Event()
        clock.now = EXPIRY
        assert await provider.terminate_expired() == 6
        for _round in range(50):
            await asyncio.sleep(0)
        assert (sender.active, len(sender.calls)) == (4, 4)
        records = provider._state._core._negotiations
        assert all(records[pid].pending_transition is not None for pid in pids)
        assert await provider._state.expired(clock.now) == ((), ())
        waiting = next(pid for pid in pids if pid not in {document["providerPid"] for _url, document in sender.calls})
        with pytest.raises(DspProtocolError) as refused:
            await provider.receive_negotiation_termination(
                waiting,
                _message(
                    "ContractNegotiationTerminationMessage",
                    providerPid=waiting,
                    consumerPid=records[waiting].consumer_pid,
                ),
                consumer=ALICE,
            )
        assert (refused.value.status_code, refused.value.code) == (401, "authorization-expired")
        sender.hold.set()
        await provider.drain_automatic()
        assert sender.peak == 4
        assert len(sender.calls) == 6
        assert all(records[pid].state == "TERMINATED" and not records[pid].delivery.out_of_sync for pid in pids)

    asyncio.run(exercise())


def test_terminations_cancelled_while_waiting_for_a_slot_still_terminate() -> None:
    async def exercise() -> None:
        sender, clock = Sender(), Clock()
        provider = _provider(sender, clock, limits={"callback_concurrency": 8})
        pids = [await _negotiation(provider, f"c{index}") for index in range(6)]
        sender.hold = asyncio.Event()
        clock.now = EXPIRY
        assert await provider.terminate_expired() == 6
        for _round in range(50):
            await asyncio.sleep(0)
        assert sender.active == 4
        assert_claims_held(provider._state, provider, quiescent=True)
        await provider.cancel_automatic()
        assert_claims_held(provider._state, provider, settled=True)
        records = provider._state._core._negotiations
        for pid in pids:
            record = records[pid]
            assert (record.state, record.pending_transition) == ("TERMINATED", None)
            assert record.delivery.out_of_sync
            assert record.delivery.last_error == "callback delivery was cancelled"
        assert sender.active == 0

        later = [await _negotiation(provider, f"d{index}", expires=clock.now) for index in range(6)]
        sender.calls.clear()
        sender.peak = 0
        sender.hold = asyncio.Event()
        assert await provider.terminate_expired() == 6
        for _round in range(50):
            await asyncio.sleep(0)
        assert sender.active == 4
        sender.hold.set()
        await provider.drain_automatic()
        assert (sender.peak, len(sender.calls)) == (4, 6)
        assert all(records[pid].state == "TERMINATED" and not records[pid].delivery.out_of_sync for pid in later)
        assert_claims_held(provider._state, provider, settled=True)

    asyncio.run(exercise())


def test_one_provider_terminates_expired_processes_from_successive_event_loops() -> None:
    """The callback scheduler belongs to the running loop, so a provider driven from a new loop strands nothing."""
    sender, clock = Sender(), Clock()
    provider = _provider(sender, clock, limits={"callback_concurrency": 8})

    async def expire_six(prefix: str) -> list[str]:
        clock.now = EXPIRY - timedelta(hours=1)
        pids = [await _negotiation(provider, f"{prefix}{index}", expires=EXPIRY) for index in range(6)]
        sender.calls.clear()
        sender.peak = 0
        sender.hold = asyncio.Event()
        clock.now = EXPIRY
        assert await provider.terminate_expired() == 6
        for _round in range(50):
            await asyncio.sleep(0)
        assert sender.active == 4
        sender.hold.set()
        await provider.drain_automatic()
        assert (sender.peak, len(sender.calls)) == (4, 6)
        return pids

    pids = asyncio.run(expire_six("a")) + asyncio.run(expire_six("b"))
    records = provider._state._core._negotiations
    for pid in pids:
        record = records[pid]
        assert (record.state, record.pending_transition, record.delivery.out_of_sync) == ("TERMINATED", None, False)
    assert asyncio.run(provider._state.expired(clock.now)) == ((), ())


@pytest.mark.parametrize("kind", ["negotiation", "transfer"])
@pytest.mark.parametrize("abandon", [False, True])
def test_any_failure_between_reservation_and_acknowledgement_releases_the_reservation(kind: str, abandon: bool) -> None:
    async def exercise() -> None:
        sender, clock = Sender(), Clock()
        provider = _provider(sender, clock)

        def build(_record: object) -> dict[str, JsonValue]:
            raise LookupError("cannot build the message")

        if kind == "negotiation":
            pid = await _negotiation(provider)
            send = provider._send_negotiation(
                pid,
                expected_states=frozenset({"REQUESTED"}),
                target_state="TERMINATED",
                path_part="termination",
                transition="termination",
                build=build,
                termination=True,
                abandon=abandon,
            )
            read = provider._state.negotiation
        else:
            _finalized_pid, agreement = await _finalized(provider, "c1")
            pid = await _transfer(provider, agreement, "t1")
            send = provider._send_transfer(
                pid,
                expected_states=frozenset({"REQUESTED"}),
                target_state="TERMINATED",
                path_part="termination",
                transition="termination",
                build=build,
                termination=True,
                abandon=abandon,
            )
            read = provider._state.transfer
        with pytest.raises(LookupError):
            await send
        record = await read(pid)
        assert record.pending_transition is None
        assert record.state == ("TERMINATED" if abandon else "REQUESTED")
        assert record.delivery.out_of_sync
        assert record.delivery.last_error == "callback failed: LookupError"

    asyncio.run(exercise())


def test_the_sweep_survives_a_failing_run_and_stops_on_cancellation(caplog: pytest.LogCaptureFixture) -> None:
    async def exercise() -> None:
        sender, clock = Sender(), Clock()
        provider = _provider(sender, clock, expiry_sweep_interval=timedelta(milliseconds=1))
        pid = await _negotiation(provider)
        clock.now = EXPIRY
        real = provider.terminate_expired
        runs: list[bool] = []

        async def terminate_expired() -> int:
            runs.append(True)
            if len(runs) == 1:
                raise RuntimeError("sweep failed")
            return await real()

        recover = provider._recover_orphans
        lost: list[bool] = []

        async def recover_orphans() -> int:
            if not lost:
                lost.append(True)
                raise _ConnectionLost("DSP state manager connection lost")
            return await recover()

        provider.terminate_expired = terminate_expired  # type: ignore[method-assign]
        provider._recover_orphans = recover_orphans  # type: ignore[method-assign]
        sweep = asyncio.create_task(provider.sweep_expired())
        deadline = time.monotonic() + 10
        while not sender.terminations() and time.monotonic() < deadline:
            await asyncio.sleep(0.001)
        assert len(runs) >= 2
        assert [document["providerPid"] for _url, document in sender.terminations()] == [pid]
        sweep.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sweep
        assert sweep.cancelled()
        await provider.drain_automatic()

    with caplog.at_level(logging.ERROR, logger="httk.serve.dsp.provider"):
        asyncio.run(exercise())
    (failed,) = [record for record in caplog.records if record.getMessage().startswith("terminating the processes")]
    assert failed.exc_info is not None and "sweep failed" in caplog.text
    # A lost state manager is reported by its handler at CRITICAL: the sweep adds no traceback.
    (lost,) = [record for record in caplog.records if record.getMessage().startswith("recovering the automatic")]
    assert lost.getMessage().endswith("failed: DSP state manager connection lost")
    assert (lost.levelno, lost.exc_info) == (logging.ERROR, None)


def test_a_shutdown_without_the_state_manager_logs_its_failures_without_tracebacks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def exercise() -> None:
        provider = _provider(Sender(), Clock())
        await provider._lifetime()

        async def lost(*_args: object) -> int:
            raise _ConnectionLost("DSP state manager connection lost")

        provider._write_voids = lost  # type: ignore[method-assign]
        provider._state.retire = lost  # type: ignore[method-assign]
        await provider._shut_down()

    with caplog.at_level(logging.ERROR, logger="httk.serve.dsp.provider"):
        asyncio.run(exercise())
    messages = [(record.getMessage(), record.exc_info) for record in caplog.records]
    assert messages == [
        ("writing the voids of terminated DSP agreements at shutdown failed: DSP state manager connection lost", None),
        ("writing the voids of terminated DSP agreements at shutdown failed: DSP state manager connection lost", None),
        ("retiring an ended DSP worker lifetime failed; it is retried later: DSP state manager connection lost", None),
    ]


def test_the_provider_application_sweeps_while_it_runs() -> None:
    sender, clock = Sender(), Clock()
    provider = _provider(
        sender,
        clock,
        authenticator=PartyAuthenticator(expires_at=EXPIRY),
        expiry_sweep_interval=timedelta(milliseconds=1),
    )
    with TestClient(create_dsp_app(provider), base_url="https://provider.example") as client:
        response = client.post("/2025-1/negotiations/request", json=_negotiation_request(), headers=as_party("alice"))
        assert response.status_code == 201, response.text
        clock.now = EXPIRY
        deadline = time.monotonic() + 10
        while not sender.terminations() and time.monotonic() < deadline:
            time.sleep(0.001)
        assert [document["providerPid"] for _url, document in sender.terminations()] == [response.json()["providerPid"]]


@pytest.mark.parametrize("mode", ["provider", "catalogue-only"])
def test_the_application_runs_the_sweep_only_in_provider_mode_and_stops_it(mode: str) -> None:
    changes: dict[str, object] = {} if mode == "provider" else {"authenticator": None}
    provider = _provider(Sender(), Clock(), **changes)
    events: list[str] = []

    async def sweep() -> None:
        events.append("started")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            events.append("cancelled")
            raise

    provider.sweep_expired = sweep  # type: ignore[method-assign]
    with TestClient(create_dsp_app(provider), base_url="https://provider.example"):
        for _round in range(1000):
            if events or mode != "provider":
                break
            time.sleep(0.001)
        assert events == (["started"] if mode == "provider" else [])
    assert events == (["started", "cancelled"] if mode == "provider" else [])


def test_the_sweep_interval_and_the_clock_are_validated() -> None:
    for interval, error in ((timedelta(0), ValueError), (timedelta(seconds=-1), ValueError), (60, TypeError)):
        with pytest.raises(error, match="expiry_sweep_interval"):
            _provider(Sender(), Clock(), expiry_sweep_interval=interval)

    async def exercise() -> None:
        provider = _provider(Sender(), lambda: EXPIRY.replace(tzinfo=None))  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="utc_clock"):
            await provider.terminate_expired()

    asyncio.run(exercise())


def test_a_reserved_expiry_termination_that_finds_no_background_capacity_is_released(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Background capacity taken between reserving and admitting: that reservation is released and logged."""

    async def exercise() -> str:
        sender, clock = Sender(), Clock()
        provider = _provider(sender, clock, limits={"pending_callbacks_per_party": 1})
        first = await _negotiation(provider, "c1")
        second = await _negotiation(provider, "c2", consumer=BOB)
        clock.now = EXPIRY
        scheduler = provider._scheduler()
        state = provider._state
        reserve = state.reserve_expired
        tokens: list[str] = []

        async def contended(*args: object, **kwargs: object) -> object:
            reserved = await reserve(*args, **kwargs)  # type: ignore[arg-type]
            tokens.extend(token for _record, token in reserved[0])
            assert scheduler.admit(BOB, background=True)  # BOB's only background slot goes elsewhere meanwhile
            return reserved

        state.reserve_expired = contended  # type: ignore[method-assign]
        assert await provider.terminate_expired() == 1
        assert [token.split(":")[2:] for token in tokens] == [["1", "expiry"], ["2", "expiry"]]
        scheduler.withdraw(BOB, background=True)
        assert (await state.negotiation(second)).pending_transition is None
        state.reserve_expired = reserve  # type: ignore[method-assign]
        await provider.drain_automatic()
        assert await provider.terminate_expired() == 1
        await provider.drain_automatic()
        assert sorted(document["providerPid"] for _url, document in sender.terminations()) == sorted([first, second])
        return second

    with caplog.at_level(logging.WARNING, logger="httk.serve.dsp.provider"):
        second = asyncio.run(exercise())
    assert [record.getMessage() for record in caplog.records] == [
        (
            "expired DSP negotiation process found no background callback capacity; its termination was released "
            f"for a later run: providerPid={second!r}"
        )
    ]


@pytest.mark.parametrize("scope", ["party", "total"])
def test_a_run_while_earlier_expiry_terminations_are_pending_counts_them(
    scope: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Background deliveries still pending count against the next run: it reserves nothing it cannot admit."""

    async def exercise() -> None:
        sender, clock = Sender(), Clock()
        sender.hold = asyncio.Event()
        limits = {"pending_callbacks_per_party": 1} if scope == "party" else {"pending_callbacks": 1}
        provider = _provider(sender, clock, limits=limits)
        pids = [
            await _negotiation(provider, "c1"),
            await _negotiation(provider, "c2", BOB if scope == "total" else ALICE),
        ]
        clock.now = EXPIRY
        assert await provider.terminate_expired() == 1
        await asyncio.sleep(0)
        assert await provider.terminate_expired() == 0
        waiting = [pid for pid in pids if (await provider._state.negotiation(pid)).pending_transition is None]
        assert len(waiting) == 1
        sender.hold.set()
        await provider.drain_automatic()
        assert await provider.terminate_expired() == 1
        await provider.drain_automatic()
        assert sorted(document["providerPid"] for _url, document in sender.terminations()) == sorted(pids)

    with caplog.at_level(logging.WARNING, logger="httk.serve.dsp.provider"):
        asyncio.run(exercise())
    assert caplog.records == []
