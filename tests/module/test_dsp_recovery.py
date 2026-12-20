"""Worker loss: providers sharing one state handler settle what a lost provider worker left owed.

A provider worker's lifetime ends when its process dies, when its last
application shuts down, or when its scheduler is replaced on a new event loop.
Each test drives two providers over one handler, or one provider across two
lifetimes, and checks that every process reaches the end state one provider
would have given it, with nothing left claimed or reserved.
"""

import asyncio
import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import timedelta

import pytest
from test_dsp_admission import (
    ALICE,
    BOB,
    CAROL,
    EXPIRY,
    FAILING,
    TARPIT,
    Clock,
    Tarpit,
    _assert_scheduler_idle,
    _finalized,
    _negotiation,
    _scheduler,
)
from test_dsp_config import PartyAuthenticator, config
from test_dsp_identity import OFFER, ONE, _message, _negotiation_request, _transfer_request
from test_dsp_state import SERVICE, ServedHandler, SuspendingHandler, assert_claims_held, served_handler

from httk.serve.dsp import DspProvider, DspPublicationRecord, create_dsp_app
from httk.serve.dsp import provider as dsp_provider
from httk.serve.dsp._scheduler import MAX_DEFERRALS, CallbackScheduler, DeferredDelivery, Delivery
from httk.serve.dsp.models import DeliveryStatus, DspProtocolError, NegotiationRecord, freeze_json
from httk.serve.dsp.state import DspStateHandler, SingleProcessMemoryStateHandler


async def _until(predicate: Callable[[], bool]) -> None:
    """Wait until ``predicate`` holds, for at most 10 s: a multiprocess handler's calls take real time."""
    deadline = time.monotonic() + 10
    rounds = 0
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("the expected state was never reached")
        rounds += 1
        await asyncio.sleep(0 if rounds < 2000 else 0.001)


class Recorder:
    """Callback sender acknowledging every message, or refusing every one with ``500`` when ``refuse`` is set."""

    def __init__(self, *, refuse: bool = False) -> None:
        self.refuse = refuse
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def __call__(self, url: str, document: dict[str, object]) -> int:
        self.calls.append((url, document))
        return 500 if self.refuse else 204

    def for_process(self, provider_pid: str) -> list[str]:
        return [str(document["@type"]) for _url, document in self.calls if document["providerPid"] == provider_pid]


def _worker(
    sender: object,
    state: DspStateHandler,
    clock: Clock | None = None,
    *,
    shutdown_drain: timedelta = timedelta(seconds=5),
    **limits: int,
) -> DspProvider:
    """Build an automatically progressing provider worker over a shared ``state``."""
    return DspProvider(
        config(),
        publications=(DspPublicationRecord(dataset=ONE),),
        authenticator=PartyAuthenticator(),
        callback_sender=sender,  # type: ignore[arg-type]
        utc_clock=clock or Clock(),
        shutdown_drain=shutdown_drain,
        limits=limits or None,  # type: ignore[arg-type]
        state=state,
    )


def _single(state: DspStateHandler) -> SingleProcessMemoryStateHandler | ServedHandler:
    assert isinstance(state, SingleProcessMemoryStateHandler | ServedHandler)
    return state


SHARED = ["single-process", "multiprocess"]
"""Handlers the providers of a test share: in memory, or a multiprocess handler of a core served in this process."""


def _shared(kind: str) -> SingleProcessMemoryStateHandler | ServedHandler:
    """Return a new, empty handler of ``kind``, whose core the test can read."""
    return SingleProcessMemoryStateHandler() if kind == "single-process" else served_handler()


@pytest.mark.parametrize("kind", SHARED)
@pytest.mark.parametrize("death", ["retired", "process-exited"])
def test_another_provider_takes_over_everything_a_lost_provider_owed(death: str, kind: str) -> None:
    """A provider dies with a delivery running, steps queued and an expiry termination reserved."""
    state = _shared(kind)
    tarpit, clock, recorder = Tarpit(), Clock(), Recorder()
    lost = _worker(tarpit, state, clock, callback_concurrency=1)
    survivor = _worker(recorder, state, clock)
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    if death == "process-exited":
        # Its lifetime is registered as the child's, which then exits.
        asyncio.run(state.register(lost._worker, child.pid, provider=SERVICE))
        lost._registered = True
    pids: dict[str, str] = {}

    async def owe() -> None:
        pids["running"] = await _negotiation(lost, ALICE, "running", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        pids["queued"] = await _negotiation(lost, ALICE, "queued", automatic=True)
        pids["expired"] = await _negotiation(lost, BOB, "expired", expires=EXPIRY)
        _pid, agreement = await _finalized(lost, CAROL, "f1")
        created = await lost.request_transfer(_transfer_request(agreement, "t1"), consumer=CAROL)
        pids["transfer"] = str(created["providerPid"])
        clock.now = EXPIRY
        assert await lost.terminate_expired() == 1

    lost_loop = asyncio.new_event_loop()
    try:
        lost_loop.run_until_complete(owe())  # the loop then stops, its deliveries suspended for good
        core = state._core
        assert core._negotiations[pids["running"]].pending_transition is not None
        assert core._negotiations[pids["expired"]].pending_transition is not None
        assert core._negotiations[pids["queued"]].claim is not None
        assert core._transfers[pids["transfer"]].claim is not None
        old = lost._worker
        child.stdin.close()  # type: ignore[union-attr]
        child.wait()

        async def take_over() -> None:
            if death == "retired":
                await state.retire(old)
            # A running delivery is failed and owed a termination; queued steps pass on; the expiry is released.
            assert await survivor._recover_orphans() == 3
            await survivor.drain_automatic()
            assert await survivor.evict_records() == 0
            assert await survivor.terminate_expired() == 1
            await survivor.drain_automatic()
            _assert_scheduler_idle(_scheduler(survivor))

        asyncio.run(take_over())
        assert old not in core._workers
        ended = {name: (record.state, record.delivery.out_of_sync) for name, record in _records(state, pids).items()}
        assert ended == {
            "running": ("TERMINATED", False),
            "queued": ("AGREED", False),
            "expired": ("TERMINATED", False),
            "transfer": ("STARTED", False),
        }
        assert recorder.for_process(pids["running"]) == ["ContractNegotiationTerminationMessage"]
        assert recorder.for_process(pids["queued"]) == ["ContractAgreementMessage"]
        assert recorder.for_process(pids["expired"]) == ["ContractNegotiationTerminationMessage"]
        assert recorder.for_process(pids["transfer"]) == ["TransferStartMessage"]
        assert_claims_held(state, survivor, settled=True)
        # The lost provider's own late settlements, if it ever ran again, change nothing.
        snapshot = _records(state, pids)
        lost_loop.run_until_complete(lost.cancel_automatic())
        assert _records(state, pids) == snapshot
    finally:
        lost_loop.close()
        if child.poll() is None:
            child.kill()
            child.wait()


def _records(state: DspStateHandler, pids: dict[str, str]) -> dict[str, object]:
    """Return the named processes' records, read from the single-process core."""
    core = _single(state)._core
    return {name: core._transfers.get(pid) or core._negotiations[pid] for name, pid in pids.items()}


def test_a_providers_own_obligation_lost_to_a_cancelled_call_is_recovered_by_its_next_sweep() -> None:
    """An expiry run cancelled after its reservation took effect leaves this worker an unheld reservation."""

    async def exercise() -> None:
        recorder, clock = Recorder(), Clock()
        state = SingleProcessMemoryStateHandler()
        provider = _worker(recorder, state, clock)
        pid = await _negotiation(provider, BOB, "e1", expires=EXPIRY)
        clock.now = EXPIRY
        reserve = state.reserve_expired

        async def cancelled(*args: object, **kwargs: object) -> object:
            await reserve(*args, **kwargs)  # type: ignore[arg-type]
            raise asyncio.CancelledError

        state.reserve_expired = cancelled  # type: ignore[method-assign]
        with pytest.raises(asyncio.CancelledError):
            await provider.terminate_expired()
        state.reserve_expired = reserve  # type: ignore[method-assign]
        token = state._core._negotiations[pid].pending_transition
        assert token is not None and token.startswith(f"{provider._worker}:") and token not in provider._held_tokens
        assert await provider._recover_orphans() == 0  # released, for the expiry run that follows
        assert state._core._negotiations[pid].pending_transition is None
        assert await provider.terminate_expired() == 1
        await provider.drain_automatic()
        assert state._core._negotiations[pid].state == "TERMINATED"
        assert recorder.for_process(pid) == ["ContractNegotiationTerminationMessage"]
        assert_claims_held(state, provider, settled=True)

    asyncio.run(exercise())


async def _owe_through_the_lifespan(provider: DspProvider, tarpit: Tarpit) -> tuple[str, str]:
    """With one callback slot, start an agreement that waits at the tarpit and queue another behind it."""
    running = await _negotiation(provider, ALICE, "running", automatic=True, tarpit=True)
    await _until(lambda: len(tarpit.waiting) == 1)
    queued = await _negotiation(provider, ALICE, "queued", automatic=True)
    return running, queued


def test_the_last_applications_shutdown_drains_the_automatic_callbacks_within_its_bound() -> None:
    async def exercise() -> None:
        tarpit = Tarpit()
        state = SingleProcessMemoryStateHandler()
        provider = _worker(tarpit, state, callback_concurrency=1)
        app = create_dsp_app(provider)
        async with app.router.lifespan_context(app):
            running, queued = await _owe_through_the_lifespan(provider, tarpit)
            worker = provider._worker
            asyncio.get_running_loop().call_later(0.05, tarpit.release_all)
        # Both were delivered while the shutdown waited, and the lifetime was retired.
        records = state._core._negotiations
        assert (records[running].state, records[queued].state) == ("AGREED", "AGREED")
        assert worker not in state._core._workers and provider._worker != worker
        assert_claims_held(state, provider, settled=True)

    asyncio.run(exercise())


class Holding:
    """Callback sender holding every message to the tarpit host, and every termination to the failing host.

    A held message waits until it is cancelled. Any other message to the
    failing host is refused with ``500``; the rest are acknowledged.
    """

    def __init__(self) -> None:
        self.held = 0

    async def __call__(self, url: str, document: dict[str, object]) -> int:
        termination = "Termination" in str(document["@type"])
        if url.startswith(FAILING) and not termination:
            return 500
        if url.startswith((TARPIT, FAILING)):
            self.held += 1
            await asyncio.Event().wait()
        return 204


@pytest.mark.parametrize("kind", SHARED)
@pytest.mark.parametrize("taker", ["another-provider", "restarted-provider"])
def test_callbacks_left_at_shutdown_are_settled_by_recovery_by_purpose(
    taker: str, kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Beyond ``shutdown_drain`` the callbacks are cancelled, settling nothing, and recovery settles them.

    A start and an agreement cancelled mid-delivery are failed and
    terminated; a termination cancelled mid-delivery is failed, keeping the
    state; a queued step is taken over.
    """
    holding, recorder, clock = Holding(), Recorder(), Clock()
    state = _shared(kind)
    provider = _worker(
        holding,
        state,
        clock,
        shutdown_drain=timedelta(milliseconds=50),
        callback_concurrency=3,
        callback_concurrency_per_host=3,
    )
    app = create_dsp_app(provider)

    async def serve() -> tuple[dict[str, str], str]:
        async with app.router.lifespan_context(app):
            # Its agreement is refused, and the termination that follows it is held: the one background slot.
            failing = _message("ContractRequestMessage", consumerPid="x1", callbackAddress=FAILING, offer=OFFER)
            terminating = await provider.request_negotiation(failing, consumer=BOB)
            await _until(lambda: holding.held == 1)
            _pid, agreement = await _finalized(provider, CAROL, "f1")
            created = await provider.request_transfer(
                _transfer_request(agreement, "t1", callback=TARPIT), consumer=CAROL
            )
            running = await _negotiation(provider, ALICE, "running", automatic=True, tarpit=True)
            await _until(lambda: holding.held == 3)
            queued = await _negotiation(provider, ALICE, "queued", automatic=True)
            # An expiry termination queues behind the background slot.
            expired = await _negotiation(provider, CAROL, "e1", expires=EXPIRY)
            clock.now = EXPIRY
            assert await provider.terminate_expired() == 1
            worker = provider._worker
        pids = {
            "start": str(created["providerPid"]),
            "agreement": running,
            "termination": str(terminating["providerPid"]),
            "queued": queued,
            "expiry": expired,
        }
        return pids, worker

    with caplog.at_level(logging.WARNING, logger="httk.serve.dsp.provider"):
        pids, worker = asyncio.run(serve())
    assert "left owed for recovery" in caplog.text
    records = _records(state, pids)
    # Each running step left its reservation and claim as they were; the queued one its claim.
    for name, purpose in (("start", "start"), ("agreement", "agreement"), ("termination", "termination")):
        record = records[name]
        assert str(record.pending_transition).startswith(f"{worker}:"), name
        assert str(record.pending_transition).endswith(f":{purpose}"), name
        assert str(record.claim).startswith(f"{worker}:") and str(record.claim).endswith(f":{purpose}"), name
    assert records["termination"].delivery.out_of_sync  # its agreement was refused
    assert records["queued"].pending_transition is None and records["queued"].delivery == DeliveryStatus()
    assert str(records["queued"].claim).startswith(f"{worker}:")
    # The queued expiry termination left its reservation too, for recovery to release.
    assert records["expiry"].state == "REQUESTED" and records["expiry"].delivery == DeliveryStatus()
    assert str(records["expiry"].pending_transition).startswith(f"{worker}:")
    assert worker not in state._core._workers
    if taker == "restarted-provider":
        provider._sender = recorder  # its application starts again, now reaching the consumer
        taking = provider
    else:
        taking = _worker(recorder, state, clock)

    async def recover() -> None:
        assert await taking._recover_orphans() == 3
        await taking.drain_automatic()
        assert await taking.terminate_expired() == 1  # released by recovery, so sent properly
        await taking.drain_automatic()

    asyncio.run(recover())
    ended = {name: (record.state, record.delivery.out_of_sync) for name, record in _records(state, pids).items()}
    assert ended == {
        "start": ("TERMINATED", False),
        "agreement": ("TERMINATED", False),
        "termination": ("REQUESTED", True),
        "queued": ("AGREED", False),
        "expiry": ("TERMINATED", False),
    }
    assert _records(state, pids)["termination"].delivery.last_error == "the worker delivering the callback was lost"
    assert recorder.for_process(pids["start"]) == ["TransferTerminationMessage"]
    assert recorder.for_process(pids["agreement"]) == ["ContractNegotiationTerminationMessage"]
    assert recorder.for_process(pids["termination"]) == []
    assert recorder.for_process(pids["queued"]) == ["ContractAgreementMessage"]
    assert recorder.for_process(pids["expiry"]) == ["ContractNegotiationTerminationMessage"]
    lost = ["callback delivery was lost with the provider worker sending it"]
    reasons = {str(document["providerPid"]): document.get("reason") for _url, document in recorder.calls}
    assert reasons[pids["start"]] == reasons[pids["agreement"]] == lost
    assert_claims_held(state, taking, settled=True)


@pytest.mark.parametrize("where", ["before", "inside"])
def test_a_step_cancelled_at_shutdown_in_its_reservation_is_sent_by_recovery(where: str) -> None:
    """Cancelled before its reservation took effect, or after, nothing was sent: recovery sends the step."""
    recorder = Recorder()
    state = SingleProcessMemoryStateHandler()
    provider = _worker(Recorder(), state, shutdown_drain=timedelta(milliseconds=20))
    reserve = state.reserve_negotiation
    stuck: list[bool] = []

    async def held(*args: object, **kwargs: object) -> object:
        if where == "inside":
            await reserve(*args, **kwargs)  # type: ignore[arg-type]
        stuck.append(True)
        await asyncio.Event().wait()
        raise AssertionError("never answered")

    state.reserve_negotiation = held  # type: ignore[method-assign]
    app = create_dsp_app(provider)

    async def serve() -> tuple[str, str]:
        async with app.router.lifespan_context(app):
            pid = await _negotiation(provider, ALICE, "n1", automatic=True)
            await _until(lambda: bool(stuck))
            return pid, provider._worker

    pid, worker = asyncio.run(serve())
    state.reserve_negotiation = reserve  # type: ignore[method-assign]
    record = state._core._negotiations[pid]
    assert (record.state, record.pending_transition, record.delivery) == ("REQUESTED", None, DeliveryStatus())
    assert str(record.claim).startswith(f"{worker}:") and str(record.claim).endswith(":agreement")
    survivor = _worker(recorder, state)

    async def recover() -> None:
        assert await survivor._recover_orphans() == 1
        await survivor.drain_automatic()

    asyncio.run(recover())
    assert state._core._negotiations[pid].state == "AGREED"
    assert recorder.for_process(pid) == ["ContractAgreementMessage"]
    assert_claims_held(state, survivor, settled=True)


def test_recovery_takes_nothing_this_worker_holds_queued_or_in_delivery() -> None:
    """A sweep tick with one delivery mid-POST and one queued, then with a recovered step queued, takes nothing."""

    async def exercise() -> None:
        tarpit = Tarpit()
        state = SingleProcessMemoryStateHandler()
        provider = _worker(tarpit, state, callback_concurrency=1)
        running, queued = await _owe_through_the_lifespan(provider, tarpit)
        pids = {"running": running, "queued": queued}
        snapshot = _records(state, pids)
        assert await provider._recover_orphans() == 0
        assert _records(state, pids) == snapshot
        # A lost worker's claim is taken over and queued behind the running delivery: held from then on.
        await state.register("lost", os.getpid(), provider=SERVICE)
        owed = _negotiation_request("o1")
        await state.create_negotiation(
            NegotiationRecord(
                "orphan", "o1", str(owed["callbackAddress"]), "REQUESTED", freeze_json(OFFER), ALICE, None
            ),
            processes_per_party=None,
            processes=None,
            claim="lost:1:agreement",
        )
        await state.retire("lost")
        assert await provider._recover_orphans() == 1
        assert _scheduler(provider).background_total == 1  # a background delivery, never a consumer's
        taken = state._core._negotiations["orphan"].claim
        assert await provider._recover_orphans() == 0
        assert state._core._negotiations["orphan"].claim == taken
        tarpit.release_all()
        await provider.drain_automatic()
        assert [state._core._negotiations[pid].state for pid in (running, queued, "orphan")] == ["AGREED"] * 3
        assert_claims_held(state, provider, settled=True)

    asyncio.run(exercise())


def _orphan(consumer_pid: str, consumer: str) -> NegotiationRecord:
    """Build a negotiation record for a lost worker's claim."""
    callback = str(_negotiation_request(consumer_pid)["callbackAddress"])
    return NegotiationRecord(consumer_pid, consumer_pid, callback, "REQUESTED", freeze_json(OFFER), consumer, None)


def test_recovery_takes_over_only_within_the_background_capacity_left() -> None:
    """One background termination is running: one slot of two is left, none for its party."""

    async def exercise() -> None:
        tarpit, clock = Tarpit(), Clock()
        state = SingleProcessMemoryStateHandler()
        provider = _worker(tarpit, state, clock, pending_callbacks=2, pending_callbacks_per_party=1)
        await _negotiation(provider, BOB, "e1", expires=EXPIRY, tarpit=True)
        clock.now = EXPIRY
        assert await provider.terminate_expired() == 1
        await _until(lambda: len(tarpit.waiting) == 1)
        await state.register("lost", os.getpid(), provider=SERVICE)
        for index, (pid, party) in enumerate((("ob", BOB), ("oa", ALICE), ("oc", CAROL)), 1):
            await state.create_negotiation(
                _orphan(pid, party), processes_per_party=None, processes=None, claim=f"lost:{index}:agreement"
            )
        await state.retire("lost")
        assert await provider._recover_orphans() == 1
        claims = {pid: str(state._core._negotiations[pid].claim) for pid in ("ob", "oa", "oc")}
        assert claims["ob"].startswith("lost:") and claims["oc"].startswith("lost:")
        assert claims["oa"].startswith(f"{provider._worker}:")
        tarpit.release_all()
        await provider.drain_automatic()

    asyncio.run(exercise())


@pytest.mark.parametrize("kind", ["negotiation", "transfer"])
def test_a_failure_recorded_as_the_shutdown_cancels_leaves_its_follow_up_termination_to_recovery(kind: str) -> None:
    """A step failed, handing its claim to a follow-up termination, and the shutdown came before it was queued."""
    refusing, recorder = Recorder(), Recorder()
    state = SingleProcessMemoryStateHandler()
    provider = _worker(refusing, state, shutdown_drain=timedelta(milliseconds=20))
    app = create_dsp_app(provider)
    name, stuck = f"fail_{kind}", []
    fail = getattr(state, name)

    async def recorded_then_cancelled(*args: object, **kwargs: object) -> object:
        await fail(*args, **kwargs)
        stuck.append(True)
        await asyncio.Event().wait()
        raise AssertionError("never answered")

    async def serve() -> tuple[str, str]:
        async with app.router.lifespan_context(app):
            if kind == "negotiation":
                pid_of: object = None
            else:
                _pid, agreement = await _finalized(provider, ALICE, "f1")
                pid_of = agreement
            setattr(state, name, recorded_then_cancelled)
            refusing.refuse = True
            if pid_of is None:
                pid = await _negotiation(provider, ALICE, "n1", automatic=True)
            else:
                provider.automatic_progression = True
                created = await provider.request_transfer(_transfer_request(str(pid_of), "t1"), consumer=ALICE)
                pid = str(created["providerPid"])
            await _until(lambda: bool(stuck))
            return pid, provider._worker

    pid, worker = asyncio.run(serve())
    vars(state).pop(name)
    record = _records(state, {"step": pid})["step"]
    assert record.delivery.out_of_sync and record.pending_transition is None
    assert str(record.claim).startswith(f"{worker}:") and str(record.claim).endswith(":termination")
    survivor = _worker(recorder, state)

    async def recover() -> None:
        assert await survivor._recover_orphans() == 1
        await survivor.drain_automatic()

    asyncio.run(recover())
    record = _records(state, {"step": pid})["step"]
    assert (record.state, record.delivery.out_of_sync) == ("TERMINATED", False)
    termination = "ContractNegotiationTerminationMessage" if kind == "negotiation" else "TransferTerminationMessage"
    assert recorder.for_process(pid) == [termination]
    assert_claims_held(state, survivor, settled=True)


def test_an_expiry_run_and_a_recovery_racing_send_one_termination() -> None:
    """While an expiry run waits for its reservations' answer, a recovery waits for the run: nothing is taken twice."""

    async def exercise() -> None:
        recorder, clock = Recorder(), Clock()
        state = SuspendingHandler()
        provider = _worker(recorder, state, clock)
        pid = await _negotiation(provider, BOB, "e1", expires=EXPIRY)
        clock.now = EXPIRY
        reserve, gate = state.reserve_expired, asyncio.Event()

        async def delayed(*args: object, **kwargs: object) -> object:
            answer = await reserve(*args, **kwargs)  # type: ignore[arg-type]
            await gate.wait()
            return answer

        state.reserve_expired = delayed  # type: ignore[method-assign]
        expiring = asyncio.ensure_future(provider.terminate_expired())
        await _until(lambda: state._core._negotiations[pid].pending_transition is not None)
        recovering = asyncio.ensure_future(provider._recover_orphans())
        for _step in range(20):
            await asyncio.sleep(0)
        gate.set()
        assert (await expiring, await recovering) == (1, 0)
        await provider.drain_automatic()
        state.reserve_expired = reserve  # type: ignore[method-assign]
        assert await provider._recover_orphans() == 0
        assert await provider.terminate_expired() == 0
        await provider.drain_automatic()
        record = state._core._negotiations[pid]
        assert (record.state, record.delivery.out_of_sync) == ("TERMINATED", False)
        assert recorder.for_process(pid) == ["ContractNegotiationTerminationMessage"]
        assert_claims_held(state, provider, settled=True)

    asyncio.run(exercise())


def test_a_recovered_claim_owing_no_known_step_is_logged_and_disowned(caplog: pytest.LogCaptureFixture) -> None:
    async def exercise() -> None:
        state = SingleProcessMemoryStateHandler()
        provider = _worker(Recorder(), state)
        pid = await _negotiation(provider, ALICE, "n1")
        await state.register("lost", os.getpid(), provider=SERVICE)
        await state.receive_negotiation(
            pid, expected_states=frozenset({"REQUESTED"}), state="REQUESTED", claim="lost:1:unknown"
        )
        await state.retire("lost")
        with caplog.at_level(logging.ERROR, logger="httk.serve.dsp.provider"):
            assert await provider._recover_orphans() == 1
        assert "could not be scheduled" in caplog.text
        assert state._core._negotiations[pid].claim is None
        _assert_scheduler_idle(_scheduler(provider))
        assert_claims_held(state, provider, settled=True)

    asyncio.run(exercise())


def test_an_ended_lifetime_whose_retirement_fails_is_retried_by_the_next_sweep_and_recovered(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A retirement failing at shutdown is logged; the next sweep tick in the process retires and recovers."""

    async def exercise() -> None:
        tarpit, recorder = Tarpit(), Recorder()
        state = SingleProcessMemoryStateHandler()
        provider = _worker(tarpit, state, shutdown_drain=timedelta(0), callback_concurrency=1)
        running = await _negotiation(provider, ALICE, "running", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        worker = provider._worker
        retire, attempts = state.retire, []

        async def flaky(name: str) -> None:
            attempts.append(name)
            if len(attempts) <= 2:
                raise RuntimeError("the handler is unreachable for a moment")
            await retire(name)

        state.retire = flaky  # type: ignore[method-assign]
        with caplog.at_level(logging.ERROR, logger="httk.serve.dsp.provider"):
            await provider._shut_down()
        assert "retiring an ended DSP worker lifetime failed" in caplog.text
        assert provider._retiring == {worker} and worker in state._core._workers
        provider._sender = recorder  # its application starts again in the same process
        # The new lifetime retries as it registers; requests then never do, however often they mint.
        for _request in range(3):
            await provider._token("x")
        assert attempts == [worker, worker] and provider._retiring == {worker}
        assert await provider._recover_orphans() == 1  # the sweep tick retries, and recovers
        assert attempts == [worker] * 3
        await provider.drain_automatic()
        assert provider._retiring == set() and worker not in state._core._workers
        assert state._core._negotiations[running].state == "TERMINATED"
        assert recorder.for_process(running) == ["ContractNegotiationTerminationMessage"]
        assert_claims_held(state, provider, settled=True)

    asyncio.run(exercise())


def test_shutdown_drain_must_be_a_non_negative_timedelta() -> None:
    state = SingleProcessMemoryStateHandler()
    with pytest.raises(ValueError, match="shutdown_drain"):
        _worker(Recorder(), state, shutdown_drain=timedelta(seconds=-1))
    with pytest.raises(TypeError, match="shutdown_drain"):
        _worker(Recorder(), state, shutdown_drain=5)  # type: ignore[arg-type]


def test_an_idle_shutdown_with_no_drain_retires_without_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    state = SingleProcessMemoryStateHandler()
    provider = _worker(Recorder(), state, shutdown_drain=timedelta(0))
    app = create_dsp_app(provider)

    async def serve() -> str:
        async with app.router.lifespan_context(app):
            pid = await _negotiation(provider, ALICE, "n1", automatic=True)
            await provider.drain_automatic()
            assert state._core._negotiations[pid].state == "AGREED"
            return provider._worker

    with caplog.at_level(logging.WARNING, logger="httk.serve.dsp.provider"):
        worker = asyncio.run(serve())
    assert "left owed" not in caplog.text
    assert worker not in state._core._workers and provider._worker != worker


def test_a_shutdown_cancelled_while_draining_still_cancels_its_callbacks_and_retires() -> None:
    async def exercise() -> None:
        tarpit, recorder = Tarpit(), Recorder()
        state = SingleProcessMemoryStateHandler()
        provider = _worker(tarpit, state, callback_concurrency=1)
        survivor = _worker(recorder, state)
        running = await _negotiation(provider, ALICE, "running", automatic=True, tarpit=True)
        await _until(lambda: len(tarpit.waiting) == 1)
        worker = provider._worker
        shutting = asyncio.ensure_future(provider._shut_down())
        for _step in range(5):
            await asyncio.sleep(0)
        shutting.cancel()
        with suppress(asyncio.CancelledError):
            await shutting
        # Its delivery was cancelled at shutdown, settling nothing, before the lifetime retired.
        assert _scheduler(provider)._running == {}
        assert worker not in state._core._workers and provider._worker != worker
        assert str(state._core._negotiations[running].pending_transition).startswith(f"{worker}:")
        assert await survivor._recover_orphans() == 1
        await survivor.drain_automatic()
        assert state._core._negotiations[running].state == "TERMINATED"
        assert recorder.for_process(running) == ["ContractNegotiationTerminationMessage"]
        assert_claims_held(state, survivor, settled=True)

    asyncio.run(exercise())


@pytest.mark.parametrize("kind", ["negotiation", "transfer"])
def test_a_step_cancelled_at_shutdown_in_its_commit_is_terminated_by_recovery(kind: str) -> None:
    """Delivered but not recorded when the shutdown cancels it: recovery fails the step and terminates."""
    sent, recorder = Recorder(), Recorder()
    state = SingleProcessMemoryStateHandler()
    provider = _worker(sent, state, shutdown_drain=timedelta(milliseconds=20))
    app = create_dsp_app(provider)
    stuck: list[bool] = []

    async def never(*_args: object, **_kwargs: object) -> bool:
        stuck.append(True)
        await asyncio.Event().wait()
        raise AssertionError("never answered")

    async def serve() -> tuple[str, str]:
        async with app.router.lifespan_context(app):
            if kind == "negotiation":
                state.commit_negotiation = never  # type: ignore[method-assign]
                pid = await _negotiation(provider, ALICE, "n1", automatic=True)
            else:
                _pid, agreement = await _finalized(provider, ALICE, "f1")
                state.commit_transfer = never  # type: ignore[method-assign]
                provider.automatic_progression = True
                created = await provider.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)
                pid = str(created["providerPid"])
            await _until(lambda: bool(stuck))
            return pid, provider._worker

    pid, worker = asyncio.run(serve())
    for name in ("commit_negotiation", "commit_transfer"):
        vars(state).pop(name, None)
    record = _records(state, {"step": pid})["step"]
    assert str(record.pending_transition).startswith(f"{worker}:") and record.delivery == DeliveryStatus()
    survivor = _worker(recorder, state)

    async def recover() -> None:
        assert await survivor._recover_orphans() == 1
        await survivor.drain_automatic()

    asyncio.run(recover())
    record = _records(state, {"step": pid})["step"]
    assert (record.state, record.delivery.out_of_sync) == ("TERMINATED", False)
    termination = "ContractNegotiationTerminationMessage" if kind == "negotiation" else "TransferTerminationMessage"
    assert recorder.for_process(pid) == [termination]
    assert_claims_held(state, survivor, settled=True)


def test_an_expiry_run_ending_early_leaves_the_reservations_it_never_reached_to_recovery() -> None:
    """A run cancelled while it releases one reservation holds none of the others afterwards."""

    async def exercise() -> None:
        recorder, clock = Recorder(), Clock()
        state = SuspendingHandler()
        provider = _worker(recorder, state, clock, pending_callbacks_per_party=2)
        pids = [await _negotiation(provider, BOB, f"e{index}", expires=EXPIRY) for index in (1, 2)]
        clock.now = EXPIRY
        scheduler = provider._scheduler()
        reserve = state.reserve_expired

        async def contended(*args: object, **kwargs: object) -> object:
            reserved = await reserve(*args, **kwargs)  # type: ignore[arg-type]
            # The party's background capacity is taken meanwhile: the first reservation is released.
            assert scheduler.admit(BOB, background=True) and scheduler.admit(BOB, background=True)
            return reserved

        state.reserve_expired = contended  # type: ignore[method-assign]
        state.gates["release_negotiation"] = asyncio.Event()
        run = asyncio.ensure_future(provider.terminate_expired())
        await _until(lambda: all(state._core._negotiations[pid].pending_transition for pid in pids))
        for _step in range(10):
            await asyncio.sleep(0)
        run.cancel()
        with suppress(asyncio.CancelledError):
            await run
        del state.gates["release_negotiation"]
        state.reserve_expired = reserve  # type: ignore[method-assign]
        for _slot in range(2):
            scheduler.withdraw(BOB, background=True)
        assert provider._held_tokens == set()
        await provider._recover_orphans()
        assert await provider.terminate_expired() == 2
        await provider.drain_automatic()
        assert [state._core._negotiations[pid].state for pid in pids] == ["TERMINATED"] * 2
        assert [recorder.for_process(pid) for pid in pids] == [["ContractNegotiationTerminationMessage"]] * 2
        assert_claims_held(state, provider, settled=True)

    asyncio.run(exercise())


def test_a_lifetime_ended_while_it_registers_registers_its_successor() -> None:
    async def exercise() -> None:
        state = SuspendingHandler()
        provider = _worker(Recorder(), state)
        gate = state.gates["register"] = asyncio.Event()
        minting = asyncio.ensure_future(provider._token("x"))
        await _until(lambda: bool(gate._waiters))
        ended = provider._worker
        provider._end_lifetime()  # the application's shutdown, meanwhile
        gate.set()
        token = await minting
        assert token.startswith(f"{provider._worker}:") and provider._worker != ended
        assert provider._worker in state._core._workers
        await provider._token("y")  # a request does not retire it
        assert ended in state._core._workers and provider._retiring == {ended}
        assert await provider._recover_orphans() == 0  # the next sweep tick does
        assert ended not in state._core._workers and provider._retiring == set()

    asyncio.run(exercise())


def test_requests_and_runs_racing_the_end_of_their_lifetime_are_refused_as_retryable() -> None:
    """A verification, and an expiry run, whose lifetime ended while the handler was called."""

    async def exercise() -> None:
        recorder, clock = Recorder(), Clock()
        state = SuspendingHandler()
        provider = _worker(recorder, state, clock)
        pid = await _negotiation(provider, ALICE, "n1", automatic=True)
        await provider.drain_automatic()
        consumer_pid = state._core._negotiations[pid].consumer_pid
        gate = state.gates["receive_negotiation"] = asyncio.Event()
        verification = _message("ContractAgreementVerificationMessage", providerPid=pid, consumerPid=consumer_pid)
        verifying = asyncio.ensure_future(provider.verify_agreement(pid, verification, consumer=ALICE))
        await _until(lambda: bool(gate._waiters))
        await provider._shut_down()
        gate.set()
        with pytest.raises(DspProtocolError) as refused:
            await verifying
        assert (refused.value.status_code, refused.value.code) == (429, "service-unavailable")
        assert state._core._negotiations[pid].state == "AGREED"
        expired = await _negotiation(provider, BOB, "e1", expires=EXPIRY)
        clock.now = EXPIRY
        gate = state.gates["reserve_expired"] = asyncio.Event()
        expiring = asyncio.ensure_future(provider.terminate_expired())
        await _until(lambda: bool(gate._waiters))
        await provider._shut_down()
        gate.set()
        assert await expiring == 0
        assert state._core._negotiations[expired].pending_transition is None
        # So is a manual send's reservation, and a sweep's recovery takes nothing.
        gate = state.gates["reserve_negotiation"] = asyncio.Event()
        sending = asyncio.ensure_future(provider.send_agreement(expired))
        await _until(lambda: bool(gate._waiters))
        await provider._shut_down()
        gate.set()
        with pytest.raises(DspProtocolError) as refused:
            await sending
        assert (refused.value.status_code, refused.value.code) == (429, "service-unavailable")
        assert state._core._negotiations[expired].pending_transition is None
        del state.gates["reserve_negotiation"]
        gate = state.gates["recover"] = asyncio.Event()
        recovering = asyncio.ensure_future(provider._recover_orphans())
        await _until(lambda: bool(gate._waiters))
        await provider._shut_down()
        gate.set()
        assert await recovering == 0

    asyncio.run(exercise())


def test_of_two_applications_stopping_at_once_exactly_one_drains_and_retires() -> None:
    async def exercise() -> None:
        state = SingleProcessMemoryStateHandler()
        provider = _worker(Recorder(), state)
        calls: list[str] = []
        shut_down, cancel = provider._shut_down, provider.cancel_automatic

        async def counted_shut_down() -> None:
            calls.append("shut down")
            await shut_down()

        async def counted_cancel() -> None:
            calls.append("cancel")
            await asyncio.sleep(0)  # the other application begins stopping meanwhile
            await cancel()

        provider._shut_down = counted_shut_down  # type: ignore[method-assign]
        provider.cancel_automatic = counted_cancel  # type: ignore[method-assign]
        stop = asyncio.Event()
        entered: list[bool] = []

        async def serve() -> None:
            app = create_dsp_app(provider)
            async with app.router.lifespan_context(app):
                entered.append(True)
                await stop.wait()

        serving = [asyncio.ensure_future(serve()) for _app in range(2)]
        await _until(lambda: len(entered) == 2)
        await provider._token("x")
        worker = provider._worker
        stop.set()
        await asyncio.gather(*serving)
        assert sorted(calls) == ["cancel", "shut down"]
        assert worker not in state._core._workers
        assert provider._running_applications == provider._stopping_applications == 0

    asyncio.run(exercise())


def test_a_lifetime_whose_worker_died_meanwhile_refuses_a_new_process_as_retryable() -> None:
    async def exercise() -> None:
        state = SingleProcessMemoryStateHandler()
        provider = _worker(Recorder(), state)
        create = state.create_negotiation

        async def racing(*args: object, **kwargs: object) -> object:
            provider._end_lifetime()  # the last application's shutdown, meanwhile
            await provider._retire_ended()
            return await create(*args, **kwargs)  # type: ignore[arg-type]

        state.create_negotiation = racing  # type: ignore[method-assign]
        with pytest.raises(DspProtocolError) as refused:
            await _negotiation(provider, ALICE, "n1", automatic=True)
        assert (refused.value.status_code, refused.value.code) == (429, "service-unavailable")
        assert state._core._negotiations == {}

    asyncio.run(exercise())


def test_every_sweep_tick_recovers_before_it_evicts_and_terminates() -> None:
    async def exercise() -> None:
        provider = _worker(Recorder(), SingleProcessMemoryStateHandler())
        provider._expiry_sweep_seconds = 0.001
        order: list[str] = []

        def step(name: str) -> object:
            async def run() -> int:
                order.append(name)
                return 0

            return run

        provider._recover_orphans = step("recover")  # type: ignore[method-assign]
        provider.evict_records = step("evict")  # type: ignore[method-assign]
        provider.terminate_expired = step("terminate")  # type: ignore[method-assign]
        task = asyncio.ensure_future(provider.sweep_expired())
        try:
            await _until(lambda: len(order) >= 3)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        assert order[:3] == ["recover", "evict", "terminate"]

    asyncio.run(exercise())


class _ForkedOs:
    """The :mod:`os` a forked child's provider module sees: the same, but for the child's process id."""

    def __init__(self, pid: int) -> None:
        self.pid = pid

    def getpid(self) -> int:
        return self.pid

    def __getattr__(self, name: str) -> object:
        return getattr(os, name)


@pytest.mark.parametrize("scheduler", ["inherited-scheduler", "no-scheduler"])
def test_a_forked_child_starts_its_own_lifetime_and_leaves_its_parents_alone(
    scheduler: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider built before a fork, as with a preloading server, registers anew in the child.

    The fork is simulated: the provider module then sees a live child's
    process id as its own.
    """
    state = SingleProcessMemoryStateHandler()
    provider = _worker(Recorder(), state)

    async def start() -> None:
        if scheduler == "inherited-scheduler":
            provider._scheduler()
        await provider._token("x")

    asyncio.run(start())
    parent = provider._worker
    # The parent also has an ended lifetime still to retire: its own business, not the child's.
    asyncio.run(state.register("ending", os.getpid(), provider=SERVICE))
    provider._retiring.add("ending")
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    try:
        monkeypatch.setattr(dsp_provider, "os", _ForkedOs(child.pid))
        token = asyncio.run(provider._token("x"))
        worker = provider._worker
        workers = state._core._workers
        assert worker != parent and token.startswith(f"{worker}:")
        assert parent in workers and workers[parent][0] == os.getpid()  # never retired by the child
        assert "ending" in workers
        assert workers[worker][0] == child.pid and provider._retiring == set()
    finally:
        monkeypatch.undo()
        assert child.stdin is not None
        child.stdin.close()
        child.wait()


def test_an_earlier_applications_shutdown_cancels_and_settles_as_before() -> None:
    """Only the last application's shutdown drains and retires; an earlier one gives every claim up at once."""

    async def exercise() -> None:
        tarpit = Tarpit()
        state = SingleProcessMemoryStateHandler()
        provider = _worker(tarpit, state, callback_concurrency=1)
        first, second = create_dsp_app(provider), create_dsp_app(provider)
        async with first.router.lifespan_context(first):
            async with second.router.lifespan_context(second):
                running, queued = await _owe_through_the_lifespan(provider, tarpit)
                worker = provider._worker
            records = state._core._negotiations
            assert records[running].delivery.out_of_sync
            assert (records[running].claim, records[queued].claim) == (None, None)
            assert provider._worker == worker and worker in state._core._workers
            assert_claims_held(state, provider, settled=True)
        assert worker not in state._core._workers

    asyncio.run(exercise())


def test_a_lifetime_ended_by_a_new_event_loop_is_retired_and_recovered_by_the_new_lifetime() -> None:
    recorder = Recorder()
    state = SingleProcessMemoryStateHandler()
    provider = _worker(recorder, state)

    async def first() -> str:
        # The loop ends with an agreement still held for its response, never released.
        batch = provider.automatic_batch()
        created = await provider.request_negotiation(_negotiation_request("n1"), consumer=ALICE, _automatic_batch=batch)
        return str(created["providerPid"])

    pid = asyncio.run(first())
    old = provider._worker
    assert old in state._core._workers and str(state._core._negotiations[pid].claim).startswith(f"{old}:")

    async def second() -> None:
        assert await provider._recover_orphans() == 1
        assert provider._worker != old and old not in state._core._workers
        await provider.drain_automatic()

    asyncio.run(second())
    assert state._core._negotiations[pid].state == "AGREED"
    assert recorder.for_process(pid) == ["ContractAgreementMessage"]
    assert_claims_held(state, provider, settled=True)


@pytest.mark.parametrize("steps", range(7))
def test_a_cancelled_recovery_loses_nothing_a_later_one_does_not_take_over(steps: int) -> None:
    """A recovery cancelled at each suspension of a remote handler, before its step took effect or after."""
    recorder = Recorder()
    state = SuspendingHandler()
    lost, survivor = _worker(Tarpit(), state), _worker(recorder, state)

    async def owe() -> str:
        batch = lost.automatic_batch()
        created = await lost.request_negotiation(_negotiation_request("n1"), consumer=ALICE, _automatic_batch=batch)
        await state.retire(lost._worker)
        return str(created["providerPid"])

    pid = asyncio.run(owe())

    async def recover() -> bool:
        task = asyncio.ensure_future(survivor._recover_orphans())
        for _step in range(steps):
            await asyncio.sleep(0)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        # Taken over, held by no delivery, when the cancellation came after the step: this worker's own orphan.
        taken = str(state._core._negotiations[pid].claim).startswith(f"{survivor._worker}:")
        assert taken or not survivor._held_claims
        await survivor._recover_orphans()
        await survivor.drain_automatic()
        return taken

    took_effect = asyncio.run(recover())
    assert state._core._negotiations[pid].state == "AGREED"
    assert recorder.for_process(pid) == ["ContractAgreementMessage"]
    assert_claims_held(state, survivor, settled=True)
    # The suspension after the step is reached: one of the cancellations comes after it took effect.
    assert took_effect is (steps >= 4)


@pytest.mark.parametrize("kind", ["suspending", "multiprocess"])
def test_a_failed_step_frees_its_claim_at_once_for_a_consumer_message_reaching_another_provider(kind: str) -> None:
    """A repeated start whose delivery failed releases its claim before its own ``disown`` runs.

    With a remote handler, a repeated transfer request may reach another
    provider between the two: it must find the transfer owed its repeated
    start again, not still claimed.
    """

    state = SuspendingHandler() if kind == "suspending" else served_handler()

    async def exercise() -> None:
        refusing, acknowledging = Recorder(), Recorder()
        first, second = _worker(refusing, state), _worker(acknowledging, state)
        _pid, agreement = await _finalized(first, ALICE, "f1")
        first.automatic_progression = False
        created = await first.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)
        transfer = str(created["providerPid"])
        await first.start_transfer(transfer)
        refusing.refuse = True
        first.automatic_progression = True
        gate = state.gates["disown"] = asyncio.Event()
        # The replay reaches the first provider, whose repeated start the consumer refuses.
        await first.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)
        await _until(lambda: len(refusing.for_process(transfer)) == 3)  # the start, then two refused attempts
        await _until(lambda: state._core._transfers[transfer].pending_transition is None)
        assert state._core._transfers[transfer].claim is None  # released at once, while its disown waits
        # Another replay reaches the second provider meanwhile: it is owed the repeated start.
        await second.request_transfer(_transfer_request(agreement, "t1"), consumer=ALICE)
        await _until(lambda: acknowledging.for_process(transfer) == ["TransferStartMessage"])
        gate.set()
        await first.drain_automatic()
        await second.drain_automatic()
        record = state._core._transfers[transfer]
        assert (record.state, record.delivery.out_of_sync) == ("STARTED", False)
        assert_claims_held(state, first, second, settled=True)

    asyncio.run(exercise())


def test_cancelling_the_scheduler_waits_for_an_exhausted_deliverys_settlement() -> None:
    """The settlement of a delivery given up for capacity runs shielded and is waited for like any other."""

    async def exercise() -> None:
        scheduler = CallbackScheduler(concurrency=1, per_host=1, per_party=10, total=10)
        gate, settled = asyncio.Event(), []

        async def run() -> None:
            raise DeferredDelivery("negotiation", 503, "no capacity", code="callback-capacity")

        async def exhausted(_deferred: DeferredDelivery) -> None:
            await gate.wait()
            settled.append(True)

        delivery = Delivery(party=ALICE, process=("negotiation", "n1"), host="h", run=run, exhausted=exhausted)
        delivery.deferrals = MAX_DEFERRALS
        scheduler.submit(delivery, admitted=False)
        await _until(lambda: bool(scheduler._settling))
        cancelling = asyncio.ensure_future(scheduler.cancel())
        for _step in range(20):
            await asyncio.sleep(0)
        assert not cancelling.done()
        gate.set()
        await cancelling
        assert settled == [True]
        _assert_scheduler_idle(scheduler)

    asyncio.run(exercise())


def test_every_sweep_tick_first_recovers_what_lost_workers_owed() -> None:
    recorder = Recorder()
    state = SingleProcessMemoryStateHandler()
    lost, survivor = _worker(Tarpit(), state), _worker(recorder, state)
    survivor._expiry_sweep_seconds = 0.001

    async def owe() -> str:
        batch = lost.automatic_batch()
        created = await lost.request_negotiation(_negotiation_request("n1"), consumer=ALICE, _automatic_batch=batch)
        await state.retire(lost._worker)
        return str(created["providerPid"])

    pid = asyncio.run(owe())

    async def sweep() -> None:
        task = asyncio.ensure_future(survivor.sweep_expired())
        try:
            await _until(lambda: state._core._negotiations[pid].state == "AGREED")
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await survivor.drain_automatic()

    asyncio.run(sweep())
    assert recorder.for_process(pid) == ["ContractAgreementMessage"]
    assert_claims_held(state, survivor, settled=True)
