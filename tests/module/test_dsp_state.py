"""Conformance tests of the DSP state handlers: process snapshots and reservation commits.

Every test taking the ``handler`` fixture runs against each handler and uses only
the public :class:`~httk.serve.dsp.state.DspStateHandler` interface.
"""

import asyncio
import pickle
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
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
from httk.serve.dsp.errors import ProcessKind
from httk.serve.dsp.models import AgreementRecord, DeliveryStatus, freeze_json
from httk.serve.dsp.state import (
    DspStateHandler,
    ProcessLimitReached,
    SingleProcessMemoryStateHandler,
    assert_transition,
)

ALICE = "urn:example:party:alice"
BOB = "urn:example:party:bob"
NOW = datetime(2026, 12, 10, tzinfo=UTC)
NO_LIMITS: dict[str, int | None] = {"processes_per_party": None, "processes": None}

HANDLERS: dict[str, Callable[[], DspStateHandler]] = {"single-process": SingleProcessMemoryStateHandler}


@pytest.fixture(params=sorted(HANDLERS))
def handler(request: pytest.FixtureRequest) -> DspStateHandler:
    """Return a new, empty handler of each kind."""
    return HANDLERS[request.param]()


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
            "provider", expected_states=frozenset({"REQUESTED"}), transition="offer", token="t1"
        )
        assert record.pending_transition is None
        assert not await handler.commit_negotiation("provider", "other", state="OFFERED", agreement=None)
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
            "provider", expected_states=frozenset({"REQUESTED"}), transition="agreement", token="t2"
        )
        agreement = AgreementRecord("urn:uuid:agreement", record.policy, "dataset", "provider", ALICE, "2026")
        assert await handler.agreement(ALICE, agreement.id) is None
        assert await handler.commit_negotiation("provider", token, state="AGREED", agreement=agreement)
        assert await handler.agreement(ALICE, agreement.id) == (agreement, "AGREED")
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
            "transfer", expected_states=frozenset({"REQUESTED"}), transition="start", token="t3"
        )
        assert await handler.fail_transfer("transfer", token, detail="acknowledgement lost", retries=2)
        with pytest.raises(TransitionRejected, match="out of sync"):
            await handler.reserve_transfer(
                "transfer", expected_states=frozenset({"REQUESTED"}), transition="start", token="t4"
            )
        _record, termination = await handler.reserve_transfer(
            "transfer", expected_states=frozenset({"REQUESTED"}), transition="termination", token="t5"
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
            "transfer", expected_states=started, transition="start", token="t6", data_credential_sha256="a" * 64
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
                "transfer", expected_states=started, transition="start", token="t7", data_credential_sha256="b" * 64
            )
            assert await handler.data_credential_transfer("a" * 64) is not None  # the old one stays until commit
            assert await handler.data_credential_transfer("b" * 64) is not None
            if settle == "commit":
                assert await handler.commit_transfer("transfer", token, state="STARTED")
                assert await handler.data_credential_transfer("a" * 64) is None
                assert (await handler.transfer("transfer")).data_credential_sha256 == "b" * 64
                # Restore the first credential for the next round.
                _record, token = await handler.reserve_transfer(
                    "transfer", expected_states=started, transition="start", token="t8", data_credential_sha256="a" * 64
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
            token="t9",
            data_credential_sha256="a" * 64,
        )
        assert await handler.commit_transfer("transfer", token, state="STARTED")
        # Failure comes last: it leaves the transfer out of sync.
        for settle in ("commit", "release", "fail"):
            _record, token = await handler.reserve_transfer(
                "transfer", expected_states=frozenset({"STARTED"}), transition="suspension", token="t10"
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
            "provider", expected_states=frozenset({"REQUESTED"}), transition="offer", token="t1"
        )
        assert not await handler.release_negotiation("provider", "other")
        assert not await handler.release_negotiation("unknown", "t1")
        assert await handler.release_negotiation("provider", "t1")
        assert await handler.negotiation("provider") == stored
        assert not await handler.release_negotiation("provider", "t1")

    asyncio.run(exercise())


def test_fail_negotiation_records_the_failure_and_an_optional_state(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        expected = frozenset({"REQUESTED"})
        for pid in ("kept", "entered", "dated"):
            await handler.create_negotiation(replace(negotiation(), provider_pid=pid), **NO_LIMITS)
            await handler.reserve_negotiation(pid, expected_states=expected, transition="offer", token=f"{pid}:1")
        assert not await handler.fail_negotiation("kept", "other", detail="lost", retries=1)
        assert await handler.fail_negotiation("kept", "kept:1", detail="lost", retries=2)
        assert await handler.fail_negotiation("entered", "entered:1", detail="gone", retries=3, state="TERMINATED")
        assert await handler.fail_negotiation("dated", "dated:1", detail="gone", retries=1, state="TERMINATED", now=NOW)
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
                pid, expected_states=frozenset({"REQUESTED"}), transition="termination", token=pid
            )
        assert await handler.commit_negotiation("n1", "n1", state="TERMINATED", agreement=None, now=NOW)
        assert await handler.commit_negotiation("n2", "n2", state="TERMINATED", agreement=None)
        assert [(await handler.negotiation(pid)).terminal_at for pid in ("n1", "n2")] == [NOW, None]
        for pid in ("t1", "t2", "t3"):
            await handler.get_or_create_transfer_for_consumer(replace(transfer(pid), consumer_pid=pid), **NO_LIMITS)
            await handler.reserve_transfer(
                pid, expected_states=frozenset({"REQUESTED"}), transition="termination", token=pid
            )
        assert await handler.commit_transfer("t1", "t1", state="TERMINATED", now=NOW)
        assert await handler.fail_transfer("t2", "t2", detail="lost", retries=1, state="TERMINATED", now=later)
        assert await handler.commit_transfer("t3", "t3", state="TERMINATED")
        assert [(await handler.transfer(pid)).terminal_at for pid in ("t1", "t2", "t3")] == [NOW, later, None]
        # A process already terminal keeps its first terminal time.
        await handler.reserve_transfer("t1", expected_states=frozenset({"TERMINATED"}), transition="x", token="t1:2")
        assert await handler.commit_transfer("t1", "t1:2", state="TERMINATED", now=later)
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
            handler.reserve_negotiation("missing", expected_states=expected, transition="offer", token="t"),
            handler.reserve_transfer("missing", expected_states=expected, transition="start", token="t"),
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
            NOW, token_prefix="w:1:expiry:", limit=4, per_party_limit=3, pending={ALICE: 2}
        )
        reserved = [record.consumer for record, _token in (*transfers, *negotiations)]
        assert Counter(reserved) == {ALICE: 1, BOB: 3}
        assert [len(transfers), len(negotiations)] == [4, 0]
        tokens = [token for _record, token in (*transfers, *negotiations)]
        assert tokens == [f"w:1:expiry:{index}" for index in range(1, 5)]
        for record, token in transfers:
            assert record.pending_transition is None  # the pre-reservation snapshot
            assert (await handler.transfer(record.provider_pid)).pending_transition == token
        # A second run reserves what is left, within its limits; the live process is never taken.
        negotiations, transfers = await handler.reserve_expired(
            NOW, token_prefix="w:2:expiry:", limit=10, per_party_limit=3, pending={}
        )
        assert Counter(record.consumer for record, _token in (*transfers, *negotiations)) == {ALICE: 3, BOB: 3}
        assert len(transfers) == 2 and "live" not in {record.provider_pid for record, _token in negotiations}
        # One call reserving both kinds numbers its tokens on, from transfers to negotiations.
        assert [token for _record, token in (*transfers, *negotiations)] == [
            f"w:2:expiry:{index}" for index in range(1, 7)
        ]
        negotiations, transfers = await handler.reserve_expired(
            NOW, token_prefix="w:3:expiry:", limit=10, per_party_limit=10, pending={}
        )
        assert transfers == () and [record.consumer for record, _token in negotiations] == [ALICE, ALICE]
        assert await handler.reserve_expired(
            NOW, token_prefix="w:4:expiry:", limit=10, per_party_limit=10, pending={}
        ) == ((), ())

    asyncio.run(exercise())


def test_reserve_expired_without_room_reserves_nothing(handler: DspStateHandler) -> None:
    async def exercise() -> None:
        await _store_expired(handler, 1)
        assert await handler.reserve_expired(
            NOW, token_prefix="w:4:expiry:", limit=0, per_party_limit=10, pending={}
        ) == ((), ())
        assert await handler.reserve_expired(
            NOW, token_prefix="w:5:expiry:", limit=10, per_party_limit=1, pending={ALICE: 1, BOB: 1}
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
        ),
        DeliveryStatus(last_error="lost", retry_count=2, out_of_sync=True),
    )
    for record in records:
        for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
            loaded = pickle.loads(pickle.dumps(record, protocol))
            assert type(loaded) is type(record) and loaded == record
            if isinstance(loaded, NegotiationRecord | TransferRecord):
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
        indexed = handler._core._data_credentials
        started = frozenset({"REQUESTED", "STARTED"})
        await handler.get_or_create_transfer_for_consumer(transfer(), **NO_LIMITS)

        async def start(token: str, digest: str) -> None:
            await handler.reserve_transfer(
                "transfer", expected_states=started, transition="start", token=token, data_credential_sha256=digest
            )

        await start("t1", "a" * 64)
        assert await handler.commit_transfer("transfer", "t1", state="STARTED")
        assert set(indexed) == {"a" * 64}
        for settle in ("commit", "release", "fail"):
            await start(f"{settle}:b", "b" * 64)
            assert set(indexed) == {"a" * 64, "b" * 64}
            if settle == "commit":
                assert await handler.commit_transfer("transfer", "commit:b", state="STARTED")
                assert set(indexed) == {"b" * 64}
                await start("commit:a", "a" * 64)
                assert await handler.commit_transfer("transfer", "commit:a", state="STARTED")
            elif settle == "release":
                assert await handler.release_transfer("transfer", "release:b")
            else:
                assert await handler.fail_transfer("transfer", "fail:b", detail="failed", retries=1)
            assert set(indexed) == {"a" * 64}

    asyncio.run(exercise())
