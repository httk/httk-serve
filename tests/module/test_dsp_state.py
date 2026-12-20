"""Conformance tests of the DSP state handlers: process snapshots and reservation commits.

Every test taking the ``handler`` fixture runs against each handler and uses only
the public :class:`~httk.serve.dsp.state.DspStateHandler` interface.
"""

import asyncio
import inspect
import os
import pickle
import shutil
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from multiprocessing.managers import BaseProxy
from multiprocessing.util import Finalize
from types import MappingProxyType

import pytest
from test_dsp_config import PartyAuthenticator, config, publication

from httk.serve.dsp import (
    DSP_CONTEXT,
    DspProvider,
    DspPublicationRecord,
    NegotiationRecord,
    TransferRecord,
    TransitionRejected,
)
from httk.serve.dsp._scheduler import Delivery
from httk.serve.dsp._state_manager import _StateManager
from httk.serve.dsp.errors import ProcessKind
from httk.serve.dsp.models import AgreementRecord, DeliveryStatus, freeze_json
from httk.serve.dsp.multiprocess import DspStateManager, MultiprocessMemoryStateHandler, _write_secret
from httk.serve.dsp.state import (
    ClaimUnchanged,
    DspStateHandler,
    ProcessLimitReached,
    SingleProcessMemoryStateHandler,
    _MemoryStateCore,
    _ProviderMismatch,
    assert_transition,
)

ALICE = "urn:example:party:alice"
BOB = "urn:example:party:bob"
NOW = datetime(2026, 12, 10, tzinfo=UTC)
NO_LIMITS: dict[str, int | None] = {"processes_per_party": None, "processes": None}

SERVICE = config().service_id
"""Identity of the test providers, which register on the handlers that tests register workers on directly."""


class SuspendingHandler(SingleProcessMemoryStateHandler):
    """Model a handler whose calls are remote: each suspends before its atomic step and after it.

    A call cancelled before its step never happened; one cancelled after it
    happened, and its result is lost, as with the multiprocess adapter. A call
    named in :attr:`gates` also waits for that event before its step.
    """

    def __init__(self) -> None:
        super().__init__()
        self.gates: dict[str, asyncio.Event] = {}


def _suspending(name: str) -> Callable[..., Awaitable[object]]:
    """Wrap one handler method of the single-process handler to suspend around its step."""
    step = getattr(SingleProcessMemoryStateHandler, name)

    async def call(self: SuspendingHandler, *args: object, **kwargs: object) -> object:
        await asyncio.sleep(0)
        gate = self.gates.get(name)
        if gate is not None:
            await gate.wait()
        result = await step(self, *args, **kwargs)
        await asyncio.sleep(0)
        return result

    return call


for _name in DspStateHandler.__abstractmethods__:
    setattr(SuspendingHandler, _name, _suspending(_name))


class ServedHandler(MultiprocessMemoryStateHandler):
    """A multiprocess handler of a core served by a manager server in this process, so that tests can read it.

    Calls cross the same socket, pickling and handler thread as with a
    :class:`DspStateManager`; only the server runs in this process, which
    watches the liveness of its own workers by retirement alone. A call named
    in :attr:`gates` waits for that event before it is made.
    """

    def __init__(self, directory: str, core: _MemoryStateCore) -> None:
        super().__init__(directory)
        self._core = core
        self.gates: dict[str, asyncio.Event] = {}


def _gated(name: str) -> Callable[..., Awaitable[object]]:
    """Wrap one handler method of the multiprocess handler to wait for its gate, if any, before its call."""
    step = getattr(MultiprocessMemoryStateHandler, name)

    async def call(self: ServedHandler, *args: object, **kwargs: object) -> object:
        gate = self.gates.get(name)
        if gate is not None:
            await gate.wait()
        return await step(self, *args, **kwargs)

    return call


for _name in DspStateHandler.__abstractmethods__:
    setattr(ServedHandler, _name, _gated(_name))


class _InProcessManager(_StateManager):
    """The manager server class, serving the core :data:`_SERVED` names instead of the server's global one."""


_SERVED: list[_MemoryStateCore] = []
_InProcessManager.register("state", callable=lambda: _SERVED[-1], proxytype=BaseProxy)
_served_directory: list[str] = []


def served_handler() -> ServedHandler:
    """Return an open handler of a new, empty core, served in this process by one server shared by every test."""
    if not _served_directory:
        directory = tempfile.mkdtemp()  # in the short TMPDIR, as a socket path must be short
        _write_secret(directory, "authkey")
        with open(os.path.join(directory, "authkey"), "rb") as file:
            authkey = file.read()
        server = _InProcessManager(address=os.path.join(directory, "socket"), authkey=authkey).get_server()
        # Removed at exit after the listener's own finalizer (priority 0) unlinked its socket; closing the
        # listener instead would leave the server's accepting thread spinning on the closed socket.
        Finalize(None, shutil.rmtree, args=(directory, True), exitpriority=-1)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        _served_directory.append(directory)
    _SERVED.append(_MemoryStateCore())  # the next proxy created, the handler's, refers to it
    handler = ServedHandler(_served_directory[0], _SERVED[-1])
    asyncio.run(handler.open())
    # Its proxy, collected in whatever thread, would release its reference over a new connection to this
    # process's server: from the server's own accepting thread, that waits for itself. The core is kept anyway.
    handler._proxy._close.cancel()  # type: ignore[union-attr]
    return handler


HANDLERS: dict[str, Callable[[], DspStateHandler]] = {
    "single-process": SingleProcessMemoryStateHandler,
    "suspending": SuspendingHandler,
}

WORKERS = ("a", "b", "w")
"""Workers the ``handler`` fixture registers, alive in this process, so that their tokens may create ownership."""


@pytest.fixture(params=sorted([*HANDLERS, "multiprocess"]))
def handler(request: pytest.FixtureRequest) -> Iterator[DspStateHandler]:
    """Return a new, empty handler of each kind, with the :data:`WORKERS` registered.

    The multiprocess handler gets a state manager of its own, started for the test.
    """
    with ExitStack() as stack:
        if request.param == "multiprocess":
            manager = stack.enter_context(DspStateManager())
            assert manager.directory is not None
            handler: DspStateHandler = MultiprocessMemoryStateHandler(manager.directory)
            asyncio.run(handler.open())
            stack.callback(asyncio.run, handler.close())
        else:
            handler = HANDLERS[request.param]()

        async def register() -> None:
            for worker in WORKERS:
                await handler.register(worker, os.getpid(), provider=SERVICE)

        asyncio.run(register())
        yield handler


def negotiation() -> NegotiationRecord:
    """Build a minimal immutable negotiation snapshot."""
    policy = freeze_json({"@id": "offer", "@type": "Offer", "target": "dataset", "permission": [{"action": "use"}]})
    assert isinstance(policy, dict) is False
    return NegotiationRecord(
        "provider", "consumer", "https://consumer.example/callback", "REQUESTED", policy, ALICE, None
    )


def transfer(provider_pid: str = "transfer", consumer: str = ALICE) -> TransferRecord:
    """Build a minimal immutable transfer snapshot."""
    return TransferRecord(
        provider_pid,
        "consumer-transfer",
        "https://consumer.example/callback",
        "agreement",
        "HttpData-PULL",
        "REQUESTED",
        consumer,
        None,
    )


def test_reservation_commits_only_its_current_token(handler: DspStateHandler) -> None:
    """A stale callback token cannot overwrite the current process snapshot."""

    async def exercise() -> None:
        await handler.create_negotiation(negotiation(), **NO_LIMITS)
        record, token = await handler.reserve_negotiation(
            "provider", expected_states=frozenset({"REQUESTED"}), transition="offer", token="w:t1"
        )
        assert record.pending_transition is None
        assert not await handler.commit_negotiation("provider", "w:other", state="OFFERED", agreement=None)
        assert (await handler.negotiation("provider")).state == "REQUESTED"
        assert await handler.commit_negotiation("provider", token, state="OFFERED", agreement=None)
        assert (await handler.negotiation("provider")).state == "OFFERED"

    asyncio.run(exercise())


def test_transfer_consumer_id_creation_is_atomic(handler: DspStateHandler) -> None:
    """Concurrent same-party creations recover one existing transfer only."""

    async def exercise() -> None:
        first = transfer()
        second = transfer("other")
        received = await asyncio.gather(
            handler.get_or_create_transfer_for_consumer(first, **NO_LIMITS),
            handler.get_or_create_transfer_for_consumer(second, **NO_LIMITS),
        )
        stored = [record for record, created in received if created]
        recovered = [record for record, created in received if not created]
        assert len(stored) == len(recovered) == 1
        assert stored[0].provider_pid == recovered[0].provider_pid
        # The repeated candidate's provider process identifier is left unused.
        unused = ({"transfer", "other"} - {stored[0].provider_pid}).pop()
        with pytest.raises(KeyError):
            await handler.transfer(unused)

    asyncio.run(exercise())


def test_transfer_idempotency_is_scoped_to_the_party(handler: DspStateHandler) -> None:
    """Two parties may use the same consumer process ID without seeing each other's transfer."""

    async def exercise() -> None:
        alices, created = await handler.get_or_create_transfer_for_consumer(transfer("alice"), **NO_LIMITS)
        assert created
        assert await handler.transfer_for_consumer(BOB, "consumer-transfer") is None
        bobs, created = await handler.get_or_create_transfer_for_consumer(transfer("bob", BOB), **NO_LIMITS)
        assert created and bobs.provider_pid != alices.provider_pid
        assert await handler.transfer_for_consumer(ALICE, "consumer-transfer") == alices
        duplicate = replace(alices, consumer_pid="consumer-transfer-2")
        with pytest.raises(ValueError, match="already exists"):
            await handler.get_or_create_transfer_for_consumer(duplicate, **NO_LIMITS)
        assert await handler.transfer_for_consumer(ALICE, "consumer-transfer-2") is None

    asyncio.run(exercise())


def test_agreements_resolve_only_for_the_party_that_negotiated_them(handler: DspStateHandler) -> None:
    """An acknowledged agreement is indexed by its negotiating party; others see none."""

    async def exercise() -> None:
        record = negotiation()
        await handler.create_negotiation(record, **NO_LIMITS)
        _snapshot, token = await handler.reserve_negotiation(
            "provider", expected_states=frozenset({"REQUESTED"}), transition="agreement", token="w:t2"
        )
        agreement = AgreementRecord("urn:uuid:agreement", record.policy, "dataset", "provider", ALICE, "2026")
        assert await handler.agreement(ALICE, agreement.id) is None
        assert await handler.commit_negotiation("provider", token, state="AGREED", agreement=agreement)
        assert await handler.agreement(ALICE, agreement.id) == (agreement, False)
        assert await handler.agreement(BOB, agreement.id) is None
        assert await handler.agreement(ALICE, "urn:uuid:other") is None

    asyncio.run(exercise())


def test_transition_failures_are_typed_in_priority_order(handler: DspStateHandler) -> None:
    """A pending callback is reported before an out-of-sync delivery, and that before an unexpected state."""

    async def exercise() -> None:
        await handler.create_negotiation(negotiation(), **NO_LIMITS)
        with pytest.raises(TransitionRejected, match="invalid from state REQUESTED"):
            await handler.receive_negotiation("provider", expected_states=frozenset({"AGREED"}), state="VERIFIED")
        record = await handler.negotiation("provider")
        assert record.state == "REQUESTED"
        out_of_sync = replace(record, delivery=DeliveryStatus(out_of_sync=True))
        pending = replace(out_of_sync, pending_transition="token")
        unexpected = frozenset({"AGREED"})
        for snapshot, message in (
            (record, "invalid from state REQUESTED"),
            (out_of_sync, "out of sync"),
            (pending, "already pending"),
        ):
            with pytest.raises(TransitionRejected, match=message):
                assert_transition(snapshot, unexpected, allow_out_of_sync=False)
        with pytest.raises(TransitionRejected, match="invalid from state REQUESTED"):
            assert_transition(out_of_sync, unexpected, allow_out_of_sync=True)
        assert_transition(out_of_sync, frozenset({"REQUESTED"}), allow_out_of_sync=True)
        updated = await handler.receive_negotiation(
            "provider", expected_states=frozenset({"REQUESTED"}), state="TERMINATED"
        )
        assert updated.state == "TERMINATED"

    asyncio.run(exercise())


def test_out_of_sync_transfer_allows_only_termination_recovery(handler: DspStateHandler) -> None:
    """An unacknowledged callback blocks normal transfer actions until termination is acknowledged."""

    async def exercise() -> None:
        await handler.get_or_create_transfer_for_consumer(transfer(), **NO_LIMITS)
        _record, token = await handler.reserve_transfer(
            "transfer", expected_states=frozenset({"REQUESTED"}), transition="start", token="w:t3"
        )
        assert await handler.fail_transfer("transfer", token, detail="acknowledgement lost", retries=2)
        with pytest.raises(TransitionRejected, match="out of sync"):
            await handler.reserve_transfer(
                "transfer", expected_states=frozenset({"REQUESTED"}), transition="start", token="w:t4"
            )
        _record, termination = await handler.reserve_transfer(
            "transfer", expected_states=frozenset({"REQUESTED"}), transition="termination", token="w:t5"
        )
        assert await handler.commit_transfer("transfer", termination, state="TERMINATED")
        assert (await handler.transfer("transfer")).delivery.out_of_sync is False

    asyncio.run(exercise())


def test_a_start_credential_is_promoted_on_commit_and_dropped_on_failure_or_release(handler: DspStateHandler) -> None:
    """The index follows the reservation: commit replaces the old digest, fail and release drop the new one."""

    async def exercise() -> None:
        await handler.get_or_create_transfer_for_consumer(transfer(), **NO_LIMITS)
        started = frozenset({"REQUESTED", "STARTED"})
        _record, token = await handler.reserve_transfer(
            "transfer", expected_states=started, transition="start", token="w:t6", data_credential_sha256="a" * 64
        )
        assert await handler.data_credential_transfer("a" * 64) is not None
        assert (await handler.data_credential_transfer("a" * 64))[1] is True  # type: ignore[index]
        assert await handler.commit_transfer("transfer", token, state="STARTED")
        record = await handler.transfer("transfer")
        assert (record.data_credential_sha256, record.pending_data_credential_sha256) == ("a" * 64, None)
        assert record.data_credential_reservation is None
        assert (await handler.data_credential_transfer("a" * 64))[1] is False  # type: ignore[index]

        # Failure comes last: it leaves the transfer out of sync.
        for settle in ("commit", "release", "fail"):
            _record, token = await handler.reserve_transfer(
                "transfer", expected_states=started, transition="start", token="w:t7", data_credential_sha256="b" * 64
            )
            assert await handler.data_credential_transfer("a" * 64) is not None  # the old one stays until commit
            assert await handler.data_credential_transfer("b" * 64) is not None
            if settle == "commit":
                assert await handler.commit_transfer("transfer", token, state="STARTED")
                assert await handler.data_credential_transfer("a" * 64) is None
                assert (await handler.transfer("transfer")).data_credential_sha256 == "b" * 64
                # Restore the first credential for the next round.
                _record, token = await handler.reserve_transfer(
                    "transfer",
                    expected_states=started,
                    transition="start",
                    token="w:t8",
                    data_credential_sha256="a" * 64,
                )
                assert await handler.commit_transfer("transfer", token, state="STARTED")
                continue
            if settle == "fail":
                assert await handler.fail_transfer("transfer", token, detail="failed", retries=1)
            else:
                assert await handler.release_transfer("transfer", token)
            record = await handler.transfer("transfer")
            assert await handler.data_credential_transfer("b" * 64) is None
            assert record.data_credential_sha256 == "a" * 64
            assert (record.pending_data_credential_sha256, record.data_credential_reservation) == (None, None)
            assert record.pending_transition is None
            assert record.delivery.out_of_sync is (settle == "fail")
            assert record.state == "STARTED"
            assert await handler.data_credential_transfer("a" * 64) == (record, False)

    asyncio.run(exercise())


def test_a_transition_without_a_credential_leaves_the_credentials_alone(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        await handler.get_or_create_transfer_for_consumer(transfer(), **NO_LIMITS)
        _record, token = await handler.reserve_transfer(
            "transfer",
            expected_states=frozenset({"REQUESTED"}),
            transition="start",
            token="w:t9",
            data_credential_sha256="a" * 64,
        )
        assert await handler.commit_transfer("transfer", token, state="STARTED")
        # Failure comes last: it leaves the transfer out of sync.
        for settle in ("commit", "release", "fail"):
            _record, token = await handler.reserve_transfer(
                "transfer", expected_states=frozenset({"STARTED"}), transition="suspension", token="w:t10"
            )
            assert (await handler.transfer("transfer")).data_credential_reservation is None
            if settle == "commit":
                assert await handler.commit_transfer("transfer", token, state="STARTED")
            elif settle == "fail":
                assert await handler.fail_transfer("transfer", token, detail="failed", retries=1)
            else:
                assert await handler.release_transfer("transfer", token)
            after = await handler.transfer("transfer")
            assert (after.data_credential_sha256, after.pending_data_credential_sha256) == ("a" * 64, None)
            assert await handler.data_credential_transfer("a" * 64) == (after, False)
        assert await handler.data_credential_transfer("b" * 64) is None

    asyncio.run(exercise())


def test_release_negotiation_ends_only_its_current_reservation(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        stored = await handler.create_negotiation(negotiation(), **NO_LIMITS)
        await handler.reserve_negotiation(
            "provider", expected_states=frozenset({"REQUESTED"}), transition="offer", token="w:t1"
        )
        assert not await handler.release_negotiation("provider", "w:other")
        assert not await handler.release_negotiation("unknown", "w:t1")
        assert await handler.release_negotiation("provider", "w:t1")
        assert await handler.negotiation("provider") == stored
        assert not await handler.release_negotiation("provider", "w:t1")

    asyncio.run(exercise())


def test_fail_negotiation_records_the_failure_and_an_optional_state(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        expected = frozenset({"REQUESTED"})
        for pid in ("kept", "entered", "dated"):
            await handler.create_negotiation(replace(negotiation(), provider_pid=pid), **NO_LIMITS)
            await handler.reserve_negotiation(pid, expected_states=expected, transition="offer", token=f"w:{pid}:1")
        assert not await handler.fail_negotiation("kept", "w:other", detail="lost", retries=1)
        assert await handler.fail_negotiation("kept", "w:kept:1", detail="lost", retries=2)
        assert await handler.fail_negotiation("entered", "w:entered:1", detail="gone", retries=3, state="TERMINATED")
        assert await handler.fail_negotiation(
            "dated", "w:dated:1", detail="gone", retries=1, state="TERMINATED", now=NOW
        )
        kept, entered, dated = [await handler.negotiation(pid) for pid in ("kept", "entered", "dated")]
        assert (kept.state, kept.pending_transition, kept.terminal_at) == ("REQUESTED", None, None)
        assert kept.delivery == DeliveryStatus(last_error="lost", retry_count=2, out_of_sync=True)
        assert (entered.state, entered.terminal_at) == ("TERMINATED", None)
        assert entered.delivery == DeliveryStatus(last_error="gone", retry_count=3, out_of_sync=True)
        assert (dated.state, dated.terminal_at) == ("TERMINATED", NOW)

    asyncio.run(exercise())


def test_settlements_record_the_terminal_time_they_are_given(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        later = NOW + timedelta(hours=1)
        for pid in ("n1", "n2"):
            await handler.create_negotiation(replace(negotiation(), provider_pid=pid), **NO_LIMITS)
            await handler.reserve_negotiation(
                pid, expected_states=frozenset({"REQUESTED"}), transition="termination", token=f"w:{pid}"
            )
        assert await handler.commit_negotiation("n1", "w:n1", state="TERMINATED", agreement=None, now=NOW)
        assert await handler.commit_negotiation("n2", "w:n2", state="TERMINATED", agreement=None)
        assert [(await handler.negotiation(pid)).terminal_at for pid in ("n1", "n2")] == [NOW, None]
        for pid in ("t1", "t2", "t3"):
            await handler.get_or_create_transfer_for_consumer(replace(transfer(pid), consumer_pid=pid), **NO_LIMITS)
            await handler.reserve_transfer(
                pid, expected_states=frozenset({"REQUESTED"}), transition="termination", token=f"w:{pid}"
            )
        assert await handler.commit_transfer("t1", "w:t1", state="TERMINATED", now=NOW)
        assert await handler.fail_transfer("t2", "w:t2", detail="lost", retries=1, state="TERMINATED", now=later)
        assert await handler.commit_transfer("t3", "w:t3", state="TERMINATED")
        assert [(await handler.transfer(pid)).terminal_at for pid in ("t1", "t2", "t3")] == [NOW, later, None]
        # A process already terminal keeps its first terminal time.
        await handler.reserve_transfer("t1", expected_states=frozenset({"TERMINATED"}), transition="x", token="w:t1:2")
        assert await handler.commit_transfer("t1", "w:t1:2", state="TERMINATED", now=later)
        assert (await handler.transfer("t1")).terminal_at == NOW

    asyncio.run(exercise())


def test_receive_transfer_commits_an_inbound_transition(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        for pid in ("t1", "t2"):
            await handler.get_or_create_transfer_for_consumer(replace(transfer(pid), consumer_pid=pid), **NO_LIMITS)
        with pytest.raises(TransitionRejected, match="invalid from state REQUESTED"):
            await handler.receive_transfer("t1", expected_states=frozenset({"STARTED"}), state="SUSPENDED")
        started = await handler.receive_transfer("t1", expected_states=frozenset({"REQUESTED"}), state="STARTED")
        assert started == await handler.transfer("t1")
        assert (started.state, started.terminal_at) == ("STARTED", None)
        completed = await handler.receive_transfer(
            "t1", expected_states=frozenset({"STARTED"}), state="COMPLETED", now=NOW
        )
        assert (completed.state, completed.terminal_at) == ("COMPLETED", NOW)
        terminated = await handler.receive_transfer("t2", expected_states=frozenset({"REQUESTED"}), state="TERMINATED")
        assert (terminated.state, terminated.terminal_at) == ("TERMINATED", None)
        negotiated = await handler.create_negotiation(negotiation(), **NO_LIMITS)
        received = await handler.receive_negotiation(
            "provider", expected_states=frozenset({"REQUESTED"}), state="TERMINATED", now=NOW
        )
        assert received == replace(negotiated, state="TERMINATED", terminal_at=NOW)

    asyncio.run(exercise())


def test_process_limits_bound_each_party_and_the_total(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        await handler.create_negotiation(negotiation(), processes_per_party=1, processes=None)
        with pytest.raises(ProcessLimitReached, match="party"):
            await handler.create_negotiation(
                replace(negotiation(), provider_pid="second"), processes_per_party=1, processes=None
            )
        with pytest.raises(ProcessLimitReached, match="party"):
            await handler.get_or_create_transfer_for_consumer(transfer(), processes_per_party=1, processes=None)
        bobs, created = await handler.get_or_create_transfer_for_consumer(
            transfer("bob", BOB), processes_per_party=1, processes=2
        )
        assert created
        with pytest.raises(ProcessLimitReached, match="provider"):
            await handler.create_negotiation(
                replace(negotiation(), provider_pid="carol", consumer="urn:example:party:carol"),
                processes_per_party=None,
                processes=2,
            )
        with pytest.raises(ProcessLimitReached, match="provider"):
            await handler.get_or_create_transfer_for_consumer(transfer(), processes_per_party=None, processes=2)
        # An existing transfer is recovered whatever the limits, and nothing refused was stored.
        assert await handler.get_or_create_transfer_for_consumer(
            transfer("other", BOB), processes_per_party=0, processes=0
        ) == (bobs, False)
        assert await _held(handler, ("provider", "second", "carol"), ("transfer", "bob", "other")) == (
            {"provider"},
            {"bob"},
        )

    asyncio.run(exercise())


def test_a_duplicate_negotiation_is_refused(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        stored = await handler.create_negotiation(negotiation(), **NO_LIMITS)
        with pytest.raises(ValueError, match="already exists"):
            await handler.create_negotiation(replace(negotiation(), consumer=BOB), **NO_LIMITS)
        assert await handler.negotiation("provider") == stored

    asyncio.run(exercise())


def test_operations_on_a_missing_process_raise_key_error(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        expected = frozenset({"REQUESTED"})
        for call in (
            handler.negotiation("missing"),
            handler.transfer("missing"),
            handler.reserve_negotiation("missing", expected_states=expected, transition="offer", token="w:t"),
            handler.reserve_transfer("missing", expected_states=expected, transition="start", token="w:t"),
            handler.receive_negotiation("missing", expected_states=expected, state="TERMINATED"),
            handler.receive_transfer("missing", expected_states=expected, state="TERMINATED"),
        ):
            with pytest.raises(KeyError):
                await call

    asyncio.run(exercise())


async def _store_expired(handler: DspStateHandler, per_party: int) -> None:
    """Store ``per_party`` expired negotiations and transfers for each of ALICE and BOB, and one live process."""
    expired = NOW - timedelta(seconds=1)
    for consumer in (ALICE, BOB):
        for index in range(per_party):
            pid = f"{consumer[-3:]}{index}"
            await handler.create_negotiation(
                replace(negotiation(), provider_pid=f"n-{pid}", consumer=consumer, consumer_expires_at=expired),
                **NO_LIMITS,
            )
            await handler.get_or_create_transfer_for_consumer(
                replace(transfer(f"t-{pid}", consumer), consumer_pid=pid, consumer_expires_at=expired), **NO_LIMITS
            )
    await handler.create_negotiation(replace(negotiation(), provider_pid="live"), **NO_LIMITS)


async def _held(
    handler: DspStateHandler, negotiations: Iterable[str], transfers: Iterable[str]
) -> tuple[set[str], set[str]]:
    """Return which of the named negotiations, then of the named transfers, the handler holds."""

    async def held(lookup: Callable[[str], Awaitable[object]], pid: str) -> bool:
        try:
            await lookup(pid)
        except KeyError:
            return False
        return True

    return (
        {pid for pid in negotiations if await held(handler.negotiation, pid)},
        {pid for pid in transfers if await held(handler.transfer, pid)},
    )


def test_reserve_expired_keeps_within_the_total_and_per_party_limits_counting_pending(
    handler: DspStateHandler,
) -> None:
    async def exercise() -> None:
        await _store_expired(handler, 3)
        # ALICE has 2 pending of 3; BOB none. At most 4 in all: transfers first.
        negotiations, transfers = await handler.reserve_expired(
            NOW, token_prefix="w:1:", limit=4, per_party_limit=3, pending={ALICE: 2}
        )
        reserved = [record.consumer for record, _token in (*transfers, *negotiations)]
        assert Counter(reserved) == {ALICE: 1, BOB: 3}
        assert [len(transfers), len(negotiations)] == [4, 0]
        tokens = [token for _record, token in (*transfers, *negotiations)]
        assert tokens == [f"w:1:{index}:expiry" for index in range(1, 5)]
        for record, token in transfers:
            assert record.pending_transition is None  # the pre-reservation snapshot
            assert (await handler.transfer(record.provider_pid)).pending_transition == token
        # A second run reserves what is left, within its limits; the live process is never taken.
        negotiations, transfers = await handler.reserve_expired(
            NOW, token_prefix="w:2:", limit=10, per_party_limit=3, pending={}
        )
        assert Counter(record.consumer for record, _token in (*transfers, *negotiations)) == {ALICE: 3, BOB: 3}
        assert len(transfers) == 2 and "live" not in {record.provider_pid for record, _token in negotiations}
        # One call reserving both kinds numbers its tokens on, from transfers to negotiations.
        assert [token for _record, token in (*transfers, *negotiations)] == [
            f"w:2:{index}:expiry" for index in range(1, 7)
        ]
        negotiations, transfers = await handler.reserve_expired(
            NOW, token_prefix="w:3:", limit=10, per_party_limit=10, pending={}
        )
        assert transfers == () and [record.consumer for record, _token in negotiations] == [ALICE, ALICE]
        assert await handler.reserve_expired(NOW, token_prefix="w:4:", limit=10, per_party_limit=10, pending={}) == (
            (),
            (),
        )

    asyncio.run(exercise())


def test_reserve_expired_without_room_reserves_nothing(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        await _store_expired(handler, 1)
        assert await handler.reserve_expired(NOW, token_prefix="w:4:", limit=0, per_party_limit=10, pending={}) == (
            (),
            (),
        )
        assert await handler.reserve_expired(
            NOW, token_prefix="w:5:", limit=10, per_party_limit=1, pending={ALICE: 1, BOB: 1}
        ) == ((), ())

    asyncio.run(exercise())


def test_evict_expired_keeps_the_processes_the_caller_names(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        await _store_expired(handler, 1)
        keep: frozenset[tuple[ProcessKind, str]] = frozenset({("negotiation", "n-ice0"), ("transfer", "t-bob0")})
        removed, kept = await handler.evict_expired(NOW, keep=keep | {("transfer", "unknown")})
        assert (removed, kept) == (2, keep)
        everything = (("n-ice0", "n-bob0", "live"), ("t-ice0", "t-bob0"))
        assert await _held(handler, *everything) == ({"n-ice0", "live"}, {"t-bob0"})
        assert await handler.evict_expired(NOW) == (2, frozenset())
        assert await _held(handler, *everything) == ({"live"}, set())

    asyncio.run(exercise())


def test_evict_retained_keeps_the_processes_the_caller_names(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        terminated = replace(negotiation(), state="TERMINATED", terminal_at=NOW - timedelta(days=1))
        await handler.create_negotiation(terminated, **NO_LIMITS)
        await handler.get_or_create_transfer_for_consumer(
            replace(transfer(), state="COMPLETED", terminal_at=NOW - timedelta(days=1)), **NO_LIMITS
        )
        retention = {"terminal_retention": timedelta(hours=1), "agreement_retention": timedelta(hours=1)}
        keep = frozenset({("negotiation", "provider"), ("transfer", "transfer")})
        assert await handler.evict_retained(NOW, **retention, keep=keep) == 0
        assert await handler.evict_retained(NOW, **retention, keep=frozenset({("transfer", "transfer")})) == 1
        assert await handler.evict_retained(NOW, **retention) == 1
        assert await _held(handler, ("provider",), ("transfer",)) == (set(), set())

    asyncio.run(exercise())


# Claims: which worker owes a process's next automatic step.


def test_a_claim_is_set_only_on_a_process_that_holds_none(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        stored = await handler.create_negotiation(negotiation(), **NO_LIMITS, claim="a:1:agreement")
        assert stored.claim == "a:1:agreement" == (await handler.negotiation("provider")).claim
        claimed = replace(negotiation(), provider_pid="claimed", claim="a:2:agreement")
        assert (await handler.create_negotiation(claimed, **NO_LIMITS, claim="b:1:agreement")).claim == "a:2:agreement"
        ended = replace(negotiation(), provider_pid="ended", state="TERMINATED", claim="a:3:agreement")
        assert (await handler.create_negotiation(ended, **NO_LIMITS, claim="b:2:agreement")).claim is None
        created, new = await handler.get_or_create_transfer_for_consumer(transfer(), **NO_LIMITS, claim="a:4:start")
        assert new and created.claim == "a:4:start"
        # A repeated candidate leaves the existing transfer, and its claim, as they are.
        assert await handler.get_or_create_transfer_for_consumer(transfer("other"), **NO_LIMITS, claim="b:3:start") == (
            created,
            False,
        )
        # A received transition always applies; it sets a claim only where none is held, and terminal clears it.
        received = await handler.receive_negotiation(
            "provider", expected_states=frozenset({"REQUESTED"}), state="ACCEPTED", claim="b:4:agreement"
        )
        assert (received.state, received.claim) == ("ACCEPTED", "a:1:agreement")
        assert await handler.disown("negotiation", "provider", "a:1:agreement")
        received = await handler.receive_negotiation(
            "provider", expected_states=frozenset({"ACCEPTED"}), state="ACCEPTED", claim="b:5:agreement"
        )
        assert received.claim == "b:5:agreement"
        received = await handler.receive_negotiation(
            "provider", expected_states=frozenset({"ACCEPTED"}), state="TERMINATED", claim="b:6:agreement"
        )
        assert (received.state, received.claim) == ("TERMINATED", None)
        started = await handler.receive_transfer(
            "transfer", expected_states=frozenset({"REQUESTED"}), state="STARTED", claim="b:7:start"
        )
        assert started.claim == "a:4:start"
        completed = await handler.receive_transfer(
            "transfer", expected_states=frozenset({"STARTED"}), state="COMPLETED"
        )
        assert completed.claim is None

    asyncio.run(exercise())


def test_settlements_keep_set_or_clear_the_claim_as_their_caller_chooses(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        expected = frozenset({"REQUESTED"})
        await handler.create_negotiation(negotiation(), **NO_LIMITS, claim="a:1:agreement")

        async def claim_after(settle: Callable[[str], Awaitable[bool]]) -> str | None:
            token = f"w:n{len(tokens)}"
            tokens.append(token)
            await handler.reserve_negotiation(
                "provider", expected_states=expected, transition="termination", token=token
            )
            assert await settle(token)
            return (await handler.negotiation("provider")).claim

        tokens: list[str] = []
        release, fail = handler.release_negotiation, handler.fail_negotiation
        # A manual operation's settlement, by default, keeps whatever claim is held.
        assert await claim_after(lambda token: release("provider", token)) == "a:1:agreement"
        assert await claim_after(lambda token: fail("provider", token, detail="x", retries=0)) == "a:1:agreement"
        # An automatic step's settlement sets the claim it passes.
        assert await claim_after(lambda token: release("provider", token, claim="a:2:x")) == "a:2:x"
        assert await claim_after(lambda token: fail("provider", token, detail="x", retries=1, claim="a:3:x")) == "a:3:x"
        unchanged = ClaimUnchanged.UNCHANGED
        assert await claim_after(lambda token: release("provider", token, claim=unchanged)) == "a:3:x"
        assert await claim_after(lambda token: fail("provider", token, detail="x", retries=1, claim=None)) is None
        # A failure into a terminal state clears the claim whatever its caller passes.
        assert (
            await claim_after(
                lambda token: fail("provider", token, detail="x", retries=1, state="TERMINATED", claim="a:4:x")
            )
            is None
        )
        # A commit clears it; so does a commit of a transfer, and transfers settle like negotiations.
        await handler.get_or_create_transfer_for_consumer(transfer(), **NO_LIMITS, claim="a:5:start")
        _record, token = await handler.reserve_transfer(
            "transfer", expected_states=expected, transition="start", token="w:t4", claim="a:5:start"
        )
        assert await handler.release_transfer("transfer", token)
        assert (await handler.transfer("transfer")).claim == "a:5:start"
        await handler.reserve_transfer("transfer", expected_states=expected, transition="start", token="w:t5")
        assert await handler.fail_transfer("transfer", "w:t5", detail="x", retries=1, claim="a:6:termination")
        assert (await handler.transfer("transfer")).claim == "a:6:termination"
        await handler.reserve_transfer(
            "transfer", expected_states=expected, transition="termination", token="w:t6", claim="a:6:termination"
        )
        assert await handler.commit_transfer("transfer", "w:t6", state="REQUESTED")
        assert (await handler.transfer("transfer")).claim is None
        await handler.reserve_transfer("transfer", expected_states=expected, transition="start", token="w:t7")
        assert await handler.release_transfer("transfer", "w:t7", claim="a:7:start")
        assert (await handler.transfer("transfer")).claim == "a:7:start"
        await handler.reserve_transfer(
            "transfer", expected_states=expected, transition="start", token="w:t8", claim="a:7:start"
        )
        assert await handler.fail_transfer(
            "transfer", "w:t8", detail="x", retries=1, state="TERMINATED", claim="a:8:termination"
        )
        assert (await handler.transfer("transfer")).claim is None

    asyncio.run(exercise())


def test_disown_clears_only_the_claim_it_names(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        await handler.create_negotiation(negotiation(), **NO_LIMITS, claim="a:1:agreement")
        await handler.get_or_create_transfer_for_consumer(transfer(), **NO_LIMITS, claim="a:2:start")
        assert not await handler.disown("negotiation", "provider", "b:1:agreement")
        assert not await handler.disown("negotiation", "missing", "a:1:agreement")
        assert not await handler.disown("transfer", "provider", "a:1:agreement")
        assert (await handler.negotiation("provider")).claim == "a:1:agreement"
        assert await handler.disown("negotiation", "provider", "a:1:agreement")
        assert await handler.disown("transfer", "transfer", "a:2:start")
        assert not await handler.disown("transfer", "transfer", "a:2:start")
        assert ((await handler.negotiation("provider")).claim, (await handler.transfer("transfer")).claim) == (
            None,
            None,
        )

    asyncio.run(exercise())


def test_an_automatic_reservation_is_refused_without_its_claim_and_changes_nothing(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        expected = frozenset({"REQUESTED"})
        await handler.create_negotiation(negotiation(), **NO_LIMITS, claim="a:1:agreement")
        await handler.get_or_create_transfer_for_consumer(transfer(), **NO_LIMITS)
        before = (await handler.negotiation("provider"), await handler.transfer("transfer"))
        with pytest.raises(TransitionRejected, match="claim"):
            await handler.reserve_negotiation(
                "provider", expected_states=expected, transition="agreement", token="w:t1", claim="b:1:agreement"
            )
        with pytest.raises(TransitionRejected, match="claim"):
            await handler.reserve_transfer(
                "transfer",
                expected_states=expected,
                transition="start",
                token="w:t2",
                data_credential_sha256="a" * 64,
                claim="b:2:start",
            )
        assert (await handler.negotiation("provider"), await handler.transfer("transfer")) == before
        assert await handler.data_credential_transfer("a" * 64) is None
        # A state the step does not expect is reported first, as before claims existed.
        with pytest.raises(TransitionRejected, match="invalid from state"):
            await handler.reserve_negotiation(
                "provider", expected_states=frozenset({"VERIFIED"}), transition="x", token="w:t3", claim="b:3:x"
            )
        record, _token = await handler.reserve_negotiation(
            "provider", expected_states=expected, transition="agreement", token="w:t4", claim="a:1:agreement"
        )
        assert record.claim == "a:1:agreement"
        assert await handler.release_negotiation("provider", "w:t4")
        # A manual operation reserves whatever claim is held.
        await handler.reserve_negotiation("provider", expected_states=expected, transition="offer", token="w:t5")

    asyncio.run(exercise())


def test_a_repeated_transfer_request_claims_its_start_only_when_one_is_owed(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        claims = {"start_claim": "a:1:start", "repeat_claim": "a:2:repeat-start"}
        for pid, state in (("requested", "REQUESTED"), ("started", "STARTED"), ("suspended", "SUSPENDED")):
            await handler.get_or_create_transfer_for_consumer(
                replace(transfer(pid), consumer_pid=pid, state=state), **NO_LIMITS
            )
        assert await handler.claim_transfer_replay("requested", **claims) == "a:1:start"
        assert (await handler.transfer("requested")).claim == "a:1:start"
        assert await handler.claim_transfer_replay("requested", **claims) is None  # claimed already
        assert await handler.claim_transfer_replay("started", **claims) == "a:2:repeat-start"
        assert await handler.claim_transfer_replay("suspended", **claims) is None
        assert await handler.claim_transfer_replay("missing", **claims) is None
        await handler.disown("transfer", "started", "a:2:repeat-start")
        _record, token = await handler.reserve_transfer(
            "started", expected_states=frozenset({"STARTED"}), transition="suspension", token="w:t1"
        )
        assert await handler.claim_transfer_replay("started", **claims) is None  # reserved
        assert await handler.fail_transfer("started", token, detail="lost", retries=2)
        assert await handler.claim_transfer_replay("started", **claims) is None  # out of sync
        assert (await handler.transfer("started")).claim is None
        assert (await handler.transfer("suspended")).claim is None

    asyncio.run(exercise())


def test_eviction_never_removes_a_reserved_or_claimed_process(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        await _store_expired(handler, 1)
        await handler.reserve_negotiation(
            "n-ice0", expected_states=frozenset({"REQUESTED"}), transition="offer", token="b:1:offer"
        )
        await handler.claim_transfer_replay("t-bob0", start_claim="b:2:start", repeat_claim="b:3:repeat-start")
        everything = (("n-ice0", "n-bob0", "live"), ("t-ice0", "t-bob0"))
        assert await handler.evict_expired(NOW) == (2, frozenset())
        assert await _held(handler, *everything) == ({"n-ice0", "live"}, {"t-bob0"})
        assert await handler.release_negotiation("n-ice0", "b:1:offer")
        assert await handler.disown("transfer", "t-bob0", "b:2:start")
        assert await handler.evict_expired(NOW) == (2, frozenset())
        assert await _held(handler, *everything) == ({"live"}, set())
        terminated = replace(negotiation(), state="TERMINATED", terminal_at=NOW - timedelta(days=1))
        await handler.create_negotiation(terminated, **NO_LIMITS)
        await handler.reserve_negotiation(
            "provider", expected_states=frozenset({"TERMINATED"}), transition="x", token="b:4:x"
        )
        retention = {"terminal_retention": timedelta(hours=1), "agreement_retention": timedelta(hours=1)}
        assert await handler.evict_retained(NOW, **retention) == 0
        assert await handler.release_negotiation("provider", "b:4:x")
        assert await handler.evict_retained(NOW, **retention) == 1

    asyncio.run(exercise())


# Finalization attempts and the voids of agreements a provider may have stored.

AGREEMENT = AgreementRecord("urn:uuid:agreement", negotiation().policy, "dataset", "provider", ALICE, "2026")
RETENTION = {"terminal_retention": timedelta(hours=1), "agreement_retention": timedelta(hours=1)}


async def _verified(handler: DspStateHandler, provider_pid: str = "provider", **changes: object) -> None:
    """Store a negotiation, agree it with :data:`AGREEMENT` and receive its verification."""
    await handler.create_negotiation(replace(negotiation(), provider_pid=provider_pid, **changes), **NO_LIMITS)
    _snapshot, token = await handler.reserve_negotiation(
        provider_pid, expected_states=frozenset({"REQUESTED"}), transition="agreement", token=f"w:{provider_pid}"
    )
    assert await handler.commit_negotiation(provider_pid, token, state="AGREED", agreement=AGREEMENT)
    await handler.receive_negotiation(provider_pid, expected_states=frozenset({"AGREED"}), state="VERIFIED")


async def _finalization(handler: DspStateHandler, provider_pid: str = "provider", *, durable: bool) -> str:
    """Reserve the finalization of a verified negotiation; return the reservation token."""
    _snapshot, token = await handler.reserve_negotiation(
        provider_pid,
        expected_states=frozenset({"VERIFIED"}),
        transition="finalized",
        token=f"w:{provider_pid}:finalized",
        durable=durable,
    )
    return token


def test_an_agreement_is_valid_from_its_finalization_attempt_until_its_negotiation_is_terminated(
    handler: DspStateHandler,
) -> None:
    async def exercise() -> None:
        await _verified(handler)
        assert await handler.agreement(ALICE, AGREEMENT.id) == (AGREEMENT, False)
        token = await _finalization(handler, durable=True)
        record = await handler.negotiation("provider")
        assert (record.finalization_attempted, record.agreement_durable, record.void_due) == (True, True, False)
        assert await handler.agreement(ALICE, AGREEMENT.id) == (AGREEMENT, True)
        # A deferred finalization releases its reservation: the attempt binds the provider all the same.
        assert await handler.release_negotiation("provider", token)
        assert await handler.agreement(ALICE, AGREEMENT.id) == (AGREEMENT, True)
        assert await handler.voids_due() == ()
        await handler.receive_negotiation(
            "provider", expected_states=frozenset({"VERIFIED"}), state="TERMINATED", now=NOW - timedelta(days=1)
        )
        assert await handler.agreement(ALICE, AGREEMENT.id) == (AGREEMENT, False)
        (due,) = await handler.voids_due()
        assert (due.provider_pid, due.state, due.void_due) == ("provider", "TERMINATED", True)
        # Neither eviction removes a negotiation whose void is due.
        assert await handler.evict_retained(NOW, **RETENTION) == 0
        assert await handler.evict_expired(NOW) == (0, frozenset())
        assert await handler.void_done("provider")
        assert not await handler.void_done("provider")
        assert not await handler.void_done("missing")
        assert await handler.voids_due() == ()
        assert await handler.evict_retained(NOW, **RETENTION) == 1

    asyncio.run(exercise())


def test_every_termination_of_a_possibly_stored_agreement_owes_its_void(handler: DspStateHandler) -> None:
    """A provider's failed or acknowledged termination and a failed finalization abandoned as terminated set ``void_due``."""

    async def exercise() -> None:
        for pid in ("committed", "failed", "abandoned"):
            await _verified(handler, pid, consumer_pid=pid)
            token = await _finalization(handler, pid, durable=True)
            assert await handler.release_negotiation(pid, token)
        _snapshot, token = await handler.reserve_negotiation(
            "committed", expected_states=frozenset({"VERIFIED"}), transition="termination", token="w:1:termination"
        )
        assert await handler.commit_negotiation("committed", token, state="TERMINATED", agreement=None)
        _snapshot, token = await handler.reserve_negotiation(
            "failed", expected_states=frozenset({"VERIFIED"}), transition="termination", token="w:2:termination"
        )
        assert await handler.fail_negotiation("failed", token, detail="lost", retries=2, state="TERMINATED")
        token = await _finalization(handler, "abandoned", durable=True)
        assert await handler.fail_negotiation("abandoned", token, detail="lost", retries=2, state="TERMINATED")
        assert {record.provider_pid for record in await handler.voids_due()} == {"committed", "failed", "abandoned"}

    asyncio.run(exercise())


def test_no_void_is_owed_for_an_agreement_never_stored_or_finalized(handler: DspStateHandler) -> None:
    """Without ``durable``, for a party that expires, without a finalization attempt, or once finalized."""

    async def exercise() -> None:
        await _verified(handler, "not-durable", consumer_pid="a")
        await _verified(handler, "expiring", consumer_pid="b", consumer_expires_at=NOW + timedelta(days=1))
        await _verified(handler, "never-attempted", consumer_pid="c")
        await _verified(handler, "finalized", consumer_pid="d")
        for pid, durable in (("not-durable", False), ("expiring", True)):
            assert await handler.release_negotiation(pid, await _finalization(handler, pid, durable=durable))
            assert (await handler.negotiation(pid)).finalization_attempted
            assert not (await handler.negotiation(pid)).agreement_durable
        token = await _finalization(handler, "finalized", durable=True)
        assert await handler.commit_negotiation("finalized", token, state="FINALIZED", agreement=None, now=NOW)
        assert (await handler.negotiation("finalized")).agreement_durable
        for pid in ("not-durable", "expiring", "never-attempted"):
            await handler.receive_negotiation(pid, expected_states=frozenset({"VERIFIED"}), state="TERMINATED")
        assert await handler.voids_due() == ()

    asyncio.run(exercise())


# Worker lifetimes: registration, liveness, and the recovery of what dead workers leave owed.


def _exited_child() -> int:
    """Return the process id of a child process that has exited and been reaped."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


@pytest.fixture(params=["pidfd", "kill"])
def liveness(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Watch worker processes through pidfds where the platform has them, and through ``os.kill`` without."""
    if request.param == "kill":
        if request.node.callspec.params.get("handler") == "multiprocess":
            pytest.skip("the manager process watches its workers, unaffected by this process")
        monkeypatch.delattr(os, "pidfd_open", raising=False)
    elif not hasattr(os, "pidfd_open"):
        pytest.skip("no pidfd_open on this platform")
    return str(request.param)


def _recover(handler: DspStateHandler, worker: str = "a", **options: object) -> Awaitable[tuple[object, ...]]:
    """Recover as ``worker`` holding nothing, without bounds unless ``options`` set them."""
    arguments: dict[str, object] = {
        "held_tokens": frozenset(),
        "held_claims": frozenset(),
        "claim_prefix": f"{worker}:100:recover:",
        "limit": 100,
        "per_party_limit": 100,
        "pending": {},
        **options,
    }
    return handler.recover(worker, **arguments)  # type: ignore[arg-type]


def test_the_first_registration_binds_the_state_to_its_provider(handler: DspStateHandler) -> None:
    """The fixture registered workers of ``SERVICE``: no other provider's worker may register."""

    async def exercise() -> None:
        await handler.register("same", os.getpid(), provider=SERVICE)
        # A ValueError of its own class, also across the manager, so that only it gets the remedy.
        with pytest.raises(_ProviderMismatch, match="already holds the processes of provider 'https://provider"):
            await handler.register("other", os.getpid(), provider="https://provider.example/services/two")
        with pytest.raises(ValueError, match="provider must be a non-empty string"):
            await handler.register("other", os.getpid(), provider="")
        await handler.retire("same")

    asyncio.run(exercise())


@pytest.mark.usefixtures("liveness")
def test_a_worker_is_alive_from_its_registration_until_retired(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        expected = frozenset({"REQUESTED"})
        await handler.create_negotiation(negotiation(), **NO_LIMITS)
        reserve = handler.reserve_negotiation
        with pytest.raises(ValueError, match="not registered"):
            await reserve("provider", expected_states=expected, transition="offer", token="x:1:offer")
        await handler.register("x", os.getpid(), provider=SERVICE)
        await handler.register("x", os.getpid(), provider=SERVICE)  # again, for the same process: nothing changes
        with pytest.raises(ValueError, match="another process"):
            await handler.register("x", os.getpid() + 1, provider=SERVICE)
        await reserve("provider", expected_states=expected, transition="offer", token="x:2:offer")
        await handler.retire("x")
        await handler.retire("x")  # a worker no longer registered: nothing changes
        # Settling what the retired worker left stays open; creating ownership for it does not.
        assert await handler.release_negotiation("provider", "x:2:offer")
        with pytest.raises(ValueError, match="not registered"):
            await reserve("provider", expected_states=expected, transition="offer", token="x:3:offer")
        with pytest.raises(ValueError, match="exited"):
            await handler.register("gone", _exited_child(), provider=SERVICE)
        for worker, pid in (("", os.getpid()), ("a:b", os.getpid()), ("y", 0), ("y", -1), ("y", 2**31), ("y", True)):
            with pytest.raises(ValueError, match="worker must|pid must"):
                await handler.register(worker, pid, provider=SERVICE)

    asyncio.run(exercise())


def test_without_a_pidfd_a_process_signalled_without_permission_is_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    """``os.kill(pid, 0)`` refused for permission still finds the process there."""
    monkeypatch.delattr(os, "pidfd_open", raising=False)
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    handler = SingleProcessMemoryStateHandler()

    def refused(pid: int, signal: int) -> None:
        raise PermissionError(pid, signal)

    try:
        asyncio.run(handler.register("c", child.pid, provider=SERVICE))
        monkeypatch.setattr(os, "kill", refused)
        asyncio.run(handler.create_negotiation(negotiation(), **NO_LIMITS, claim="c:1:agreement"))
        assert set(handler._core._workers) == {"c"}
    finally:
        monkeypatch.undo()
        assert child.stdin is not None
        child.stdin.close()
        child.wait()


@pytest.mark.usefixtures("liveness")
def test_a_worker_whose_process_exited_is_not_registered_again(handler: DspStateHandler) -> None:
    """Not even for the process id it was registered with."""
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    asyncio.run(handler.register("ended", child.pid, provider=SERVICE))
    assert child.stdin is not None
    child.stdin.close()
    child.wait()
    with pytest.raises(ValueError, match="exited"):
        asyncio.run(handler.register("ended", child.pid, provider=SERVICE))


@pytest.mark.usefixtures("liveness")
def test_a_worker_whose_process_exits_is_dead(handler: DspStateHandler) -> None:
    """A worker of another process dies with that process: its pidfd (or ``os.kill``) says so."""

    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)

    async def claim_as_child() -> None:
        await handler.register("c", child.pid, provider=SERVICE)
        await handler.create_negotiation(negotiation(), **NO_LIMITS, claim="c:1:agreement")

    try:
        asyncio.run(claim_as_child())
    finally:
        assert child.stdin is not None
        child.stdin.close()
        child.wait()

    async def exercise() -> None:
        with pytest.raises(ValueError, match="not registered"):
            await handler.create_negotiation(replace(negotiation(), provider_pid="other"), **NO_LIMITS, claim="c:2:x")
        (recovered,) = await _recover(handler)
        assert recovered.claim == "a:100:recover:1:agreement" == (await handler.negotiation("provider")).claim

    asyncio.run(exercise())


def test_every_operation_creating_ownership_refuses_a_dead_worker_and_changes_nothing(
    handler: DspStateHandler,
) -> None:
    async def exercise() -> None:
        expired = replace(negotiation(), consumer_expires_at=NOW - timedelta(seconds=1))
        await handler.create_negotiation(expired, **NO_LIMITS)
        await handler.get_or_create_transfer_for_consumer(transfer(), **NO_LIMITS)
        await handler.register("x", os.getpid(), provider=SERVICE)
        await handler.retire("x")
        snapshot = (await handler.negotiation("provider"), await handler.transfer("transfer"))
        expected = frozenset({"REQUESTED"})
        refused: list[Awaitable[object]] = [
            handler.create_negotiation(replace(negotiation(), provider_pid="new"), **NO_LIMITS, claim="x:1:agreement"),
            handler.get_or_create_transfer_for_consumer(
                replace(transfer("new"), consumer_pid="new"), **NO_LIMITS, claim="unknown:1:start"
            ),
            handler.receive_negotiation("provider", expected_states=expected, state="ACCEPTED", claim="x:2:agreement"),
            handler.receive_transfer("transfer", expected_states=expected, state="STARTED", claim="x:3:start"),
            handler.reserve_negotiation("provider", expected_states=expected, transition="offer", token="x:4:offer"),
            handler.reserve_transfer("transfer", expected_states=expected, transition="start", token="x:5:start"),
            handler.reserve_expired(NOW, token_prefix="x:6:", limit=10, per_party_limit=10, pending={}),
            handler.claim_transfer_replay("transfer", start_claim="a:7:start", repeat_claim="x:8:repeat-start"),
            handler.claim_transfer_replay("transfer", start_claim="x:9:start", repeat_claim="a:10:repeat-start"),
            _recover(handler, "x"),
        ]
        for call in refused:
            with pytest.raises(ValueError, match="not registered"):
                await call
        assert (await handler.negotiation("provider"), await handler.transfer("transfer")) == snapshot
        with pytest.raises(KeyError):
            await handler.negotiation("new")
        with pytest.raises(ValueError, match="counter"):
            await _recover(handler, claim_prefix="b:1:recover:")
        with pytest.raises(ValueError, match="counter"):
            await _recover(handler, claim_prefix="a:recover:")

    asyncio.run(exercise())


def test_recovery_takes_no_own_token_minted_at_or_after_the_claim_prefix(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        await handler.create_negotiation(negotiation(), **NO_LIMITS)
        expected = frozenset({"REQUESTED"})
        await handler.reserve_negotiation("provider", expected_states=expected, transition="offer", token="a:100:offer")
        assert await _recover(handler) == ()  # the prefix's own counter, 100: minted after the held sets were read
        assert (await handler.negotiation("provider")).pending_transition == "a:100:offer"

    asyncio.run(exercise())


def test_recovery_gives_a_terminal_process_no_claim(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        terminated = replace(negotiation(), state="TERMINATED", terminal_at=NOW)
        await handler.create_negotiation(terminated, **NO_LIMITS)
        await handler.register("x", os.getpid(), provider=SERVICE)
        await handler.reserve_negotiation(
            "provider", expected_states=frozenset({"TERMINATED"}), transition="agreement", token="x:1:agreement"
        )
        await handler.retire("x")
        assert await _recover(handler) == ()
        record = await handler.negotiation("provider")
        assert (record.state, record.pending_transition, record.claim) == ("TERMINATED", None, None)

    asyncio.run(exercise())


async def _owed_by_d(handler: DspStateHandler) -> None:
    """Have worker ``d`` leave one process of each orphan kind, then retire it.

    Every process belongs to ALICE; ``b`` stays alive.
    """
    requested, started = frozenset({"REQUESTED"}), frozenset({"STARTED"})
    await handler.register("d", os.getpid(), provider=SERVICE)
    claims = {
        "agreement": "d:1:agreement",
        "termination": "d:4:termination",
        "live-claim": "b:1:agreement",
        "busy": "d:8:finalized",
        "claim-only": "d:9:agreement",
    }
    for pid in ("agreement", "offer", "termination", "expiry", "live-claim", "busy", "claim-only"):
        await handler.create_negotiation(replace(negotiation(), provider_pid=pid), **NO_LIMITS, claim=claims.get(pid))
    # An automatic agreement being delivered: its claim and its reservation.
    await handler.reserve_negotiation(
        "agreement", expected_states=requested, transition="agreement", token="d:2:agreement", claim="d:1:agreement"
    )
    # A manual offer being delivered.
    await handler.reserve_negotiation("offer", expected_states=requested, transition="offer", token="d:3:offer")
    # An automatic termination being delivered, under its own claim.
    await handler.reserve_negotiation(
        "termination",
        expected_states=requested,
        transition="termination",
        token="d:5:termination",
        claim="d:4:termination",
    )
    # An expiry termination being delivered.
    await handler.reserve_negotiation(
        "expiry", expected_states=requested, transition="termination", token="d:6:1:expiry"
    )
    # Another live worker's claim, and a dead manual termination.
    await handler.reserve_negotiation(
        "live-claim", expected_states=requested, transition="termination", token="d:7:termination"
    )
    # A dead claim on a process a live worker has reserved: left until that settles.
    await handler.reserve_negotiation("busy", expected_states=requested, transition="offer", token="b:2:offer")
    # A queued automatic step ("claim-only"): a claim only.
    # A repeated start being delivered, with its new credential, after an acknowledged start.
    await handler.get_or_create_transfer_for_consumer(transfer("repeat"), **NO_LIMITS)
    await handler.reserve_transfer(
        "repeat", expected_states=requested, transition="start", token="d:10:start", data_credential_sha256="a" * 64
    )
    await handler.commit_transfer("repeat", "d:10:start", state="STARTED")
    assert await handler.claim_transfer_replay("repeat", start_claim="d:11:start", repeat_claim="d:12:repeat-start")
    await handler.reserve_transfer(
        "repeat",
        expected_states=started,
        transition="repeat-start",
        token="d:13:repeat-start",
        data_credential_sha256="b" * 64,
        claim="d:12:repeat-start",
    )
    # A start being delivered, with its credential.
    await handler.get_or_create_transfer_for_consumer(
        replace(transfer("start"), consumer_pid="start"), **NO_LIMITS, claim="d:14:start"
    )
    await handler.reserve_transfer(
        "start",
        expected_states=requested,
        transition="start",
        token="d:15:start",
        data_credential_sha256="c" * 64,
        claim="d:14:start",
    )
    await handler.retire("d")


def test_recovery_settles_each_orphaned_reservation_by_its_purpose_and_hands_over_the_steps_owed(
    handler: DspStateHandler,
) -> None:
    async def exercise() -> None:
        await _owed_by_d(handler)
        recovered = await _recover(handler)
        assert {(record.provider_pid, record.claim) for record in recovered} == {
            ("start", "a:100:recover:1:termination"),
            ("agreement", "a:100:recover:2:termination"),
            ("offer", "a:100:recover:3:termination"),
            ("claim-only", "a:100:recover:4:agreement"),
        }
        for record in recovered:
            stored = await (handler.transfer if isinstance(record, TransferRecord) else handler.negotiation)(
                record.provider_pid
            )
            assert stored == record
        lost = DeliveryStatus(last_error="the worker delivering the callback was lost", retry_count=0, out_of_sync=True)

        async def outcome(pid: str) -> tuple[object, ...]:
            record = await handler.negotiation(pid)
            return (record.state, record.pending_transition, record.claim, record.delivery)

        # Any other purpose fails out of sync, and its process is owed a termination.
        assert await outcome("agreement") == ("REQUESTED", None, "a:100:recover:2:termination", lost)
        assert await outcome("offer") == ("REQUESTED", None, "a:100:recover:3:termination", lost)
        # A termination fails out of sync, keeping its state; its own claim ends with it.
        assert await outcome("termination") == ("REQUESTED", None, None, lost)
        # An expiry termination is released, so that the next expiry run reserves it properly.
        assert await outcome("expiry") == ("REQUESTED", None, None, DeliveryStatus())
        # A live worker's claim is kept; a reservation of a live worker keeps a dead claim waiting.
        assert await outcome("live-claim") == ("REQUESTED", None, "b:1:agreement", lost)
        assert await outcome("busy") == ("REQUESTED", "b:2:offer", "d:8:finalized", DeliveryStatus())
        # A claim alone passes on with its action.
        assert await outcome("claim-only") == ("REQUESTED", None, "a:100:recover:4:agreement", DeliveryStatus())
        # A repeated start is released: only its new credential is dropped, and its claim ends with it.
        repeat = await handler.transfer("repeat")
        assert (repeat.state, repeat.pending_transition, repeat.claim, repeat.delivery) == (
            "STARTED",
            None,
            None,
            DeliveryStatus(),
        )
        assert await handler.data_credential_transfer("a" * 64) == (repeat, False)
        assert await handler.data_credential_transfer("b" * 64) is None
        # A start fails out of sync, dropping its credential, and is owed a termination.
        start = await handler.transfer("start")
        assert (start.state, start.pending_transition, start.delivery) == ("REQUESTED", None, lost)
        assert await handler.data_credential_transfer("c" * 64) is None
        # Once the live reservation settles, the dead claim it waited for passes on too.
        assert await handler.release_negotiation("busy", "b:2:offer")
        held = frozenset(str(record.claim) for record in recovered)
        (busy,) = await _recover(handler, claim_prefix="a:101:recover:", held_claims=held)
        assert (busy.provider_pid, busy.claim) == ("busy", "a:101:recover:1:finalized")
        assert (
            await _recover(handler, claim_prefix="a:102:recover:", held_claims=held | {"a:101:recover:1:finalized"})
            == ()
        )

    asyncio.run(exercise())


def test_recovery_takes_this_workers_own_obligations_only_when_it_no_longer_holds_them(
    handler: DspStateHandler,
) -> None:
    async def exercise() -> None:
        requested = frozenset({"REQUESTED"})
        for pid in ("held", "unheld", "claimed", "late"):
            await handler.create_negotiation(replace(negotiation(), provider_pid=pid), **NO_LIMITS)
        await handler.reserve_negotiation("held", expected_states=requested, transition="offer", token="a:1:offer")
        await handler.reserve_negotiation("unheld", expected_states=requested, transition="offer", token="a:2:offer")
        await handler.receive_negotiation(
            "claimed", expected_states=requested, state="REQUESTED", claim="a:3:agreement"
        )
        # Minted after the held sets were read, as the prefix's counter tells.
        await handler.receive_negotiation("late", expected_states=requested, state="REQUESTED", claim="a:200:agreement")
        recovered = await _recover(handler, held_tokens=frozenset({"a:1:offer"}), held_claims=frozenset({"a:9:x"}))
        assert sorted((record.provider_pid, record.claim) for record in recovered) == [
            ("claimed", "a:100:recover:2:agreement"),
            ("unheld", "a:100:recover:1:termination"),
        ]
        assert (await handler.negotiation("held")).pending_transition == "a:1:offer"
        assert (await handler.negotiation("late")).claim == "a:200:agreement"
        # Another worker's own obligations are not this worker's to recover while it lives.
        assert await _recover(handler, "b") == ()

    asyncio.run(exercise())


def test_recovery_hands_over_steps_within_its_limits_and_settles_the_rest_regardless(
    handler: DspStateHandler,
) -> None:
    async def exercise() -> None:
        requested = frozenset({"REQUESTED"})
        await handler.register("d", os.getpid(), provider=SERVICE)
        for index, consumer in enumerate((ALICE, ALICE, ALICE, BOB, BOB)):
            pid = f"claimed{index}"
            await handler.create_negotiation(
                replace(negotiation(), provider_pid=pid, consumer=consumer), **NO_LIMITS, claim=f"d:{index}:agreement"
            )
        await handler.create_negotiation(replace(negotiation(), provider_pid="expiry"), **NO_LIMITS)
        await handler.reserve_negotiation("expiry", expected_states=requested, transition="x", token="d:9:1:expiry")
        await handler.retire("d")
        # No room: only what needs no delivery is settled.
        assert await _recover(handler, limit=0) == ()
        assert (await handler.negotiation("expiry")).pending_transition is None
        # ALICE has one pending of two; at most three in all.
        recovered = await _recover(handler, limit=3, per_party_limit=2, pending={ALICE: 1})
        assert [(record.consumer, record.claim) for record in recovered] == [
            (ALICE, "a:100:recover:1:agreement"),
            (BOB, "a:100:recover:2:agreement"),
            (BOB, "a:100:recover:3:agreement"),
        ]
        held = {str(record.claim) for record in recovered}
        recovered = await _recover(
            handler, claim_prefix="a:101:recover:", held_claims=frozenset(held), per_party_limit=1
        )
        assert [(record.provider_pid, record.claim) for record in recovered] == [
            ("claimed1", "a:101:recover:1:agreement")
        ]
        held.add("a:101:recover:1:agreement")
        (last,) = await _recover(handler, claim_prefix="a:102:recover:", held_claims=frozenset(held))
        assert last.provider_pid == "claimed2"

    asyncio.run(exercise())


def _held_by(delivery: Delivery) -> object:
    """Return the claim or reservation token a provider's delivery holds, read from its settlement closure."""
    assert delivery.cancelled is not None
    (held,) = [
        value
        for name, value in inspect.getclosurevars(delivery.cancelled).nonlocals.items()
        if name in ("claim", "token")
    ]
    return held


def assert_claims_held(
    handler: DspStateHandler, *providers: DspProvider, quiescent: bool = False, settled: bool = False
) -> None:
    """Check that every claim and reservation of each provider is one it holds locally.

    A record's claim carrying a provider's worker prefix must be among its
    held claims, and such a reservation token among its held tokens or under a
    held expiry-run prefix. With ``quiescent``, when no request is being
    handled, also the converse: every held claim and token is held by a live
    delivery (queued, running or settling), or is on a record whose process
    has one or a delivery held for its response, or, for a token, falls under
    a held prefix. With
    ``settled``, once everything has quiesced, nothing is held and no record
    carries a claim or a reservation. Reads the core directly.

    :param handler: Single-process or served handler the providers share.
    :param providers: Providers to check.
    :param quiescent: Also check the converse.
    :param settled: Also require that everything has settled.
    """
    assert isinstance(handler, SingleProcessMemoryStateHandler | ServedHandler)
    keyed = [
        *((("negotiation", pid), record) for pid, record in handler._core._negotiations.items()),
        *((("transfer", pid), record) for pid, record in handler._core._transfers.items()),
    ]
    records = [record for _key, record in keyed]
    for provider in providers:
        worker = f"{provider._worker}:"
        for record in records:
            if record.claim is not None and record.claim.startswith(worker):
                assert record.claim in provider._held_claims, record
            token = record.pending_transition
            if token is not None and token.startswith(worker):
                assert token in provider._held_tokens, record
        if quiescent:
            scheduler = provider._callback_scheduler
            deliveries = (
                []
                if scheduler is None
                else [
                    *(delivery for queue in scheduler._queues.values() for delivery in queue),
                    *scheduler._running.values(),
                    *scheduler._settling.values(),
                ]
            )
            live = set() if scheduler is None else scheduler.processes()
            owned = {_held_by(delivery) for delivery in deliveries}
            owned |= {
                item for key, record in keyed if key in live for item in (record.claim, record.pending_transition)
            }
            assert provider._held_claims <= owned, provider._held_claims - owned
            for token in provider._held_tokens:
                assert token in owned, token
        if settled:
            assert (provider._held_claims, provider._held_tokens) == (set(), set())
    if settled:
        assert [record for record in records if record.claim or record.pending_transition] == []


def _frozen(value: object) -> bool:
    """Return whether every container in a JSON value is immutable, as :func:`freeze_json` builds them."""
    if isinstance(value, Mapping):
        return isinstance(value, MappingProxyType) and all(_frozen(item) for item in value.values())
    if isinstance(value, list | dict):
        return False
    return not isinstance(value, tuple) or all(_frozen(item) for item in value)


def test_records_pickle_exactly_with_frozen_policies() -> None:
    """Records cross a process boundary by pickle: equal afterwards, with their policy JSON frozen again."""
    policy = freeze_json(
        {
            "@id": "urn:uuid:agreement",
            "@type": "Agreement",
            "target": "dataset",
            "permission": [{"action": "use", "constraint": [{"leftOperand": "count", "rightOperand": 3}]}],
            "nested": {"ratio": 0.25, "flags": [True, False, None], "empty": {}, "list": []},
        }
    )
    assert isinstance(policy, Mapping)
    agreement = AgreementRecord("urn:uuid:agreement", policy, "dataset", "provider", ALICE, "2026-12-10T00:00:00Z")
    expires = datetime(2027, 1, 1, 12, 30, tzinfo=UTC)
    records: tuple[object, ...] = (
        agreement,
        replace(
            negotiation(),
            state="FINALIZED",
            consumer_expires_at=expires,
            agreement=agreement,
            pending_transition="w:1:finalize",
            delivery=DeliveryStatus(last_error="timed out", retry_count=3, out_of_sync=True),
            terminal_at=NOW,
            claim="w:3:finalized",
        ),
        replace(
            transfer(),
            state="STARTED",
            consumer_expires_at=expires,
            data_credential_sha256="a" * 64,
            pending_data_credential_sha256="b" * 64,
            data_credential_reservation="w:2:start",
            pending_transition="w:2:start",
            delivery=DeliveryStatus(last_error="refused", retry_count=1, out_of_sync=False),
            terminal_at=NOW,
            claim="w:4:repeat-start",
        ),
        DeliveryStatus(last_error="lost", retry_count=2, out_of_sync=True),
    )
    assert pickle.loads(pickle.dumps(ClaimUnchanged.UNCHANGED)) is ClaimUnchanged.UNCHANGED
    for record in records:
        for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
            loaded = pickle.loads(pickle.dumps(record, protocol))
            assert type(loaded) is type(record) and loaded == record
            if isinstance(loaded, NegotiationRecord | TransferRecord):
                assert loaded.claim is not None and loaded.claim.startswith("w:")
                assert loaded.consumer_expires_at == expires and loaded.consumer_expires_at.tzinfo is UTC
                assert loaded.terminal_at == NOW and loaded.terminal_at.tzinfo is UTC
            if isinstance(loaded, NegotiationRecord):
                assert loaded.agreement is not None and _frozen(loaded.agreement.policy)
                assert _frozen(loaded.policy)
            if isinstance(loaded, AgreementRecord):
                assert _frozen(loaded.policy) and loaded.policy["nested"] == policy["nested"]


async def _accept(_url: str, _document: dict[str, object]) -> int:
    """Acknowledge every callback."""
    return 204


def _provider(handler: DspStateHandler, **options: object) -> DspProvider:
    """Build a manually progressed provider of one dataset over ``handler``."""
    return DspProvider(
        config(),
        publications=(DspPublicationRecord(dataset=publication()),),
        authenticator=PartyAuthenticator(),
        automatic_progression=False,
        callback_sender=_accept,
        state=handler,
        **options,  # type: ignore[arg-type]
    )


async def _request(provider: DspProvider, **options: object) -> str:
    """Request a negotiation of the dataset as ALICE; return its provider process identifier."""
    item = publication()
    offer = {"@id": item.offer_id, "@type": "Offer", "target": item.dataset.id, "permission": [{"action": "use"}]}
    created = await provider.request_negotiation(
        {
            "@context": [DSP_CONTEXT],
            "@type": "ContractRequestMessage",
            "consumerPid": "consumer",
            "callbackAddress": "https://consumer.example/callback",
            "offer": offer,
        },
        consumer=ALICE,
        **options,  # type: ignore[arg-type]
    )
    return str(created["providerPid"])


def test_providers_sharing_a_handler_share_their_processes(handler: DspStateHandler) -> None:
    """A negotiation requested through one provider is advanced and seen through another."""

    async def exercise() -> None:
        first, second = _provider(handler), _provider(handler)
        pid = await _request(first)
        assert await second.get_negotiation(pid, consumer=ALICE) == await first.get_negotiation(pid, consumer=ALICE)
        await second.send_agreement(pid)
        assert (await first.get_negotiation(pid, consumer=ALICE))["state"] == "AGREED"
        assert (await handler.negotiation(pid)).agreement is not None

    asyncio.run(exercise())


def test_the_provider_hands_the_handler_utc_datetimes(handler: DspStateHandler) -> None:
    """Aware datetimes of another offset are normalized to :data:`datetime.UTC` before they cross."""
    plus_two = timezone(timedelta(hours=2))

    async def exercise() -> None:
        provider = _provider(handler, utc_clock=lambda: datetime(2026, 12, 10, 14, tzinfo=plus_two))
        pid = await _request(provider, consumer_expires_at=datetime(2027, 1, 1, 2, tzinfo=plus_two))
        await provider.terminate_negotiation(pid)
        record = await handler.negotiation(pid)
        assert record.state == "TERMINATED"
        assert record.consumer_expires_at == datetime(2027, 1, 1, tzinfo=UTC)
        assert record.terminal_at == datetime(2026, 12, 10, 12, tzinfo=UTC)
        assert record.consumer_expires_at.tzinfo is UTC and record.terminal_at.tzinfo is UTC

    asyncio.run(exercise())


def test_the_provider_state_must_be_a_handler() -> None:
    with pytest.raises(TypeError, match="state must be a DspStateHandler"):
        DspProvider(
            config(),
            publications=(DspPublicationRecord(dataset=publication()),),
            state=object(),  # type: ignore[arg-type]
        )


# The in-memory core's own invariants: these tests read its indexes, so they
# run against the single-process handler only.


def test_single_process_credential_index_holds_only_live_digests() -> None:
    """Commit, release and failure leave exactly the digests that still resolve indexed."""

    async def exercise() -> None:
        handler = SingleProcessMemoryStateHandler()
        await handler.register("w", os.getpid(), provider=SERVICE)
        indexed = handler._core._data_credentials
        started = frozenset({"REQUESTED", "STARTED"})
        await handler.get_or_create_transfer_for_consumer(transfer(), **NO_LIMITS)

        async def start(token: str, digest: str) -> None:
            await handler.reserve_transfer(
                "transfer",
                expected_states=started,
                transition="start",
                token=f"w:{token}",
                data_credential_sha256=digest,
            )

        await start("t1", "a" * 64)
        assert await handler.commit_transfer("transfer", "w:t1", state="STARTED")
        assert set(indexed) == {"a" * 64}
        for settle in ("commit", "release", "fail"):
            await start(f"{settle}:b", "b" * 64)
            assert set(indexed) == {"a" * 64, "b" * 64}
            if settle == "commit":
                assert await handler.commit_transfer("transfer", "w:commit:b", state="STARTED")
                assert set(indexed) == {"b" * 64}
                await start("commit:a", "a" * 64)
                assert await handler.commit_transfer("transfer", "w:commit:a", state="STARTED")
            elif settle == "release":
                assert await handler.release_transfer("transfer", "w:release:b")
            else:
                assert await handler.fail_transfer("transfer", "w:fail:b", detail="failed", retries=1)
            assert set(indexed) == {"a" * 64}

    asyncio.run(exercise())


def test_single_process_core_forgets_dead_workers_at_once(liveness: str) -> None:
    """Recovery forgets every dead worker, closing its pidfd, even one still named by a claim or reservation.

    An unknown worker is dead alike, so what it owns is recovered all the
    same; and a pid reused by a new process can never bring it back.
    """
    handler = SingleProcessMemoryStateHandler()
    workers = handler._core._workers
    children = [
        subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        for _child in range(3)
    ]

    async def setup() -> None:
        await handler.register("a", os.getpid(), provider=SERVICE)
        await handler.register("e", children[2].pid, provider=SERVICE)  # owns nothing
        for name, child in zip("cd", children, strict=False):
            await handler.register(name, child.pid, provider=SERVICE)
            await handler.create_negotiation(
                replace(negotiation(), provider_pid=name), **NO_LIMITS, claim=f"{name}:1:agreement"
            )

    try:
        asyncio.run(setup())
    finally:
        for child in children:
            assert child.stdin is not None
            child.stdin.close()
            child.wait()
    assert workers["a"][1] is None  # a worker of this process needs no pidfd
    pidfds = {name: workers[name][1] for name in "cde"}
    assert all((pidfd is not None) is (liveness == "pidfd") for pidfd in pidfds.values())
    asyncio.run(
        handler.reserve_negotiation("d", expected_states=frozenset({"REQUESTED"}), transition="o", token="a:1:o")
    )
    # "d" still owns its claim behind a live reservation, and is forgotten all the same; so is "e".
    (recovered,) = asyncio.run(_recover(handler, held_tokens=frozenset({"a:1:o"})))
    assert recovered.provider_pid == "c"
    assert set(workers) == {"a"}
    for pidfd in pidfds.values():
        if pidfd is not None:
            with pytest.raises(OSError):
                os.fstat(pidfd)  # closed when forgotten
    asyncio.run(handler.release_negotiation("d", "a:1:o"))
    held = frozenset({str(recovered.claim)})
    (again,) = asyncio.run(_recover(handler, claim_prefix="a:101:recover:", held_claims=held))
    assert (again.provider_pid, again.claim) == ("d", "a:101:recover:1:agreement")
