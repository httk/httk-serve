"""Tests for locked DSP process snapshots and reservation commits."""

import asyncio
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from httk.serve.dsp import NegotiationRecord, TransferRecord, TransitionRejected
from httk.serve.dsp.errors import ProcessKind
from httk.serve.dsp.models import AgreementRecord, DeliveryStatus, freeze_json
from httk.serve.dsp.state import DspState, assert_transition

ALICE = "urn:example:party:alice"
BOB = "urn:example:party:bob"
NOW = datetime(2026, 12, 10, tzinfo=UTC)
NO_LIMITS: dict[str, int | None] = {"processes_per_party": None, "processes": None}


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


def test_reservation_commits_only_its_current_token() -> None:
    """A stale callback token cannot overwrite the current process snapshot."""

    async def exercise() -> None:
        state = DspState()
        await state.create_negotiation(negotiation(), **NO_LIMITS)
        record, token = await state.reserve_negotiation(
            "provider", expected_states=frozenset({"REQUESTED"}), transition="offer", token="t1"
        )
        assert record.pending_transition is None
        assert not await state.commit_negotiation("provider", "other", state="OFFERED", agreement=None)
        assert (await state.negotiation("provider")).state == "REQUESTED"
        assert await state.commit_negotiation("provider", token, state="OFFERED", agreement=None)
        assert (await state.negotiation("provider")).state == "OFFERED"

    asyncio.run(exercise())


def test_transfer_consumer_id_creation_is_atomic() -> None:
    """Concurrent same-party creations recover one existing transfer only."""

    async def exercise() -> None:
        state = DspState()
        first = transfer()
        second = transfer("other")
        received = await asyncio.gather(
            state.get_or_create_transfer_for_consumer(first, **NO_LIMITS),
            state.get_or_create_transfer_for_consumer(second, **NO_LIMITS),
        )
        stored = [record for record, created in received if created]
        recovered = [record for record, created in received if not created]
        assert len(stored) == len(recovered) == 1
        assert stored[0].provider_pid == recovered[0].provider_pid
        # The repeated candidate's provider process identifier is left unused.
        assert set(state._core._transfers) == {stored[0].provider_pid}

    asyncio.run(exercise())


def test_transfer_idempotency_is_scoped_to_the_party() -> None:
    """Two parties may use the same consumer process ID without seeing each other's transfer."""

    async def exercise() -> None:
        state = DspState()
        alices, created = await state.get_or_create_transfer_for_consumer(transfer("alice"), **NO_LIMITS)
        assert created
        assert await state.transfer_for_consumer(BOB, "consumer-transfer") is None
        bobs, created = await state.get_or_create_transfer_for_consumer(transfer("bob", BOB), **NO_LIMITS)
        assert created and bobs.provider_pid != alices.provider_pid
        assert await state.transfer_for_consumer(ALICE, "consumer-transfer") == alices
        duplicate = replace(alices, consumer_pid="consumer-transfer-2")
        with pytest.raises(ValueError, match="already exists"):
            await state.get_or_create_transfer_for_consumer(duplicate, **NO_LIMITS)
        assert await state.transfer_for_consumer(ALICE, "consumer-transfer-2") is None

    asyncio.run(exercise())


def test_agreements_resolve_only_for_the_party_that_negotiated_them() -> None:
    """An acknowledged agreement is indexed by its negotiating party; others see none."""

    async def exercise() -> None:
        state = DspState()
        record = negotiation()
        await state.create_negotiation(record, **NO_LIMITS)
        _snapshot, token = await state.reserve_negotiation(
            "provider", expected_states=frozenset({"REQUESTED"}), transition="agreement", token="t2"
        )
        agreement = AgreementRecord("urn:uuid:agreement", record.policy, "dataset", "provider", ALICE, "2026")
        assert await state.agreement(ALICE, agreement.id) is None
        assert await state.commit_negotiation("provider", token, state="AGREED", agreement=agreement)
        assert await state.agreement(ALICE, agreement.id) == (agreement, "AGREED")
        assert await state.agreement(BOB, agreement.id) is None
        assert await state.agreement(ALICE, "urn:uuid:other") is None

    asyncio.run(exercise())


def test_transition_failures_are_typed_in_priority_order() -> None:
    """A pending callback is reported before an out-of-sync delivery, and that before an unexpected state."""

    async def exercise() -> None:
        state = DspState()
        await state.create_negotiation(negotiation(), **NO_LIMITS)
        with pytest.raises(TransitionRejected, match="invalid from state REQUESTED"):
            await state.receive_negotiation("provider", expected_states=frozenset({"AGREED"}), state="VERIFIED")
        record = await state.negotiation("provider")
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
        updated = await state.receive_negotiation(
            "provider", expected_states=frozenset({"REQUESTED"}), state="TERMINATED"
        )
        assert updated.state == "TERMINATED"

    asyncio.run(exercise())


def test_out_of_sync_transfer_allows_only_termination_recovery() -> None:
    """An unacknowledged callback blocks normal transfer actions until termination is acknowledged."""

    async def exercise() -> None:
        state = DspState()
        await state.get_or_create_transfer_for_consumer(transfer(), **NO_LIMITS)
        _record, token = await state.reserve_transfer(
            "transfer", expected_states=frozenset({"REQUESTED"}), transition="start", token="t3"
        )
        assert await state.fail_transfer("transfer", token, detail="acknowledgement lost", retries=2)
        with pytest.raises(TransitionRejected, match="out of sync"):
            await state.reserve_transfer(
                "transfer", expected_states=frozenset({"REQUESTED"}), transition="start", token="t4"
            )
        _record, termination = await state.reserve_transfer(
            "transfer", expected_states=frozenset({"REQUESTED"}), transition="termination", token="t5"
        )
        assert await state.commit_transfer("transfer", termination, state="TERMINATED")
        assert (await state.transfer("transfer")).delivery.out_of_sync is False

    asyncio.run(exercise())


def test_a_start_credential_is_promoted_on_commit_and_dropped_on_failure_or_release() -> None:
    """The index follows the reservation: commit replaces the old digest, fail and release drop the new one."""

    async def exercise() -> None:
        state = DspState()
        await state.get_or_create_transfer_for_consumer(transfer(), **NO_LIMITS)
        started = frozenset({"REQUESTED", "STARTED"})
        _record, token = await state.reserve_transfer(
            "transfer", expected_states=started, transition="start", token="t6", data_credential_sha256="a" * 64
        )
        assert await state.data_credential_transfer("a" * 64) is not None
        assert (await state.data_credential_transfer("a" * 64))[1] is True  # type: ignore[index]
        assert await state.commit_transfer("transfer", token, state="STARTED")
        record = await state.transfer("transfer")
        assert (record.data_credential_sha256, record.pending_data_credential_sha256) == ("a" * 64, None)
        assert record.data_credential_reservation is None
        assert (await state.data_credential_transfer("a" * 64))[1] is False  # type: ignore[index]

        for settle in ("commit", "fail", "release"):
            _record, token = await state.reserve_transfer(
                "transfer", expected_states=started, transition="start", token="t7", data_credential_sha256="b" * 64
            )
            assert await state.data_credential_transfer("a" * 64) is not None  # the old one stays until commit
            assert await state.data_credential_transfer("b" * 64) is not None
            if settle == "commit":
                assert await state.commit_transfer("transfer", token, state="STARTED")
                assert await state.data_credential_transfer("a" * 64) is None
                assert (await state.transfer("transfer")).data_credential_sha256 == "b" * 64
                # Restore the first credential for the next round.
                _record, token = await state.reserve_transfer(
                    "transfer", expected_states=started, transition="start", token="t8", data_credential_sha256="a" * 64
                )
                assert await state.commit_transfer("transfer", token, state="STARTED")
                continue
            if settle == "fail":
                assert await state.fail_transfer("transfer", token, detail="failed", retries=1)
            else:
                assert await state.release_transfer("transfer", token)
            record = await state.transfer("transfer")
            assert await state.data_credential_transfer("b" * 64) is None
            assert record.data_credential_sha256 == "a" * 64
            assert (record.pending_data_credential_sha256, record.data_credential_reservation) == (None, None)
            assert record.pending_transition is None
            assert record.delivery.out_of_sync is (settle == "fail")
            assert record.state == "STARTED"
            assert set(state._core._data_credentials) == {"a" * 64}
            if settle == "fail":
                state._core._transfers["transfer"] = replace(record, delivery=type(record.delivery)())

    asyncio.run(exercise())


def test_a_transition_without_a_credential_leaves_the_credentials_alone() -> None:
    async def exercise() -> None:
        state = DspState()
        await state.get_or_create_transfer_for_consumer(transfer(), **NO_LIMITS)
        _record, token = await state.reserve_transfer(
            "transfer",
            expected_states=frozenset({"REQUESTED"}),
            transition="start",
            token="t9",
            data_credential_sha256="a" * 64,
        )
        assert await state.commit_transfer("transfer", token, state="STARTED")
        before = await state.transfer("transfer")
        for settle in ("commit", "fail", "release"):
            _record, token = await state.reserve_transfer(
                "transfer", expected_states=frozenset({"STARTED"}), transition="suspension", token="t10"
            )
            assert (await state.transfer("transfer")).data_credential_reservation is None
            if settle == "commit":
                assert await state.commit_transfer("transfer", token, state="STARTED")
            elif settle == "fail":
                assert await state.fail_transfer("transfer", token, detail="failed", retries=1)
                state._core._transfers["transfer"] = replace(
                    await state.transfer("transfer"), delivery=type(before.delivery)()
                )
            else:
                assert await state.release_transfer("transfer", token)
            after = await state.transfer("transfer")
            assert (after.data_credential_sha256, after.pending_data_credential_sha256) == ("a" * 64, None)
            assert set(state._core._data_credentials) == {"a" * 64}
        assert await state.data_credential_transfer("a" * 64) is not None
        assert await state.data_credential_transfer("b" * 64) is None

    asyncio.run(exercise())


async def _expired_state(per_party: int) -> DspState:
    """Store ``per_party`` expired negotiations and transfers for each of ALICE and BOB, and one live process."""
    state = DspState()
    expired = NOW - timedelta(seconds=1)
    for consumer in (ALICE, BOB):
        for index in range(per_party):
            pid = f"{consumer[-3:]}{index}"
            await state.create_negotiation(
                replace(negotiation(), provider_pid=f"n-{pid}", consumer=consumer, consumer_expires_at=expired),
                **NO_LIMITS,
            )
            await state.get_or_create_transfer_for_consumer(
                replace(transfer(f"t-{pid}", consumer), consumer_pid=pid, consumer_expires_at=expired), **NO_LIMITS
            )
    await state.create_negotiation(replace(negotiation(), provider_pid="live"), **NO_LIMITS)
    return state


def test_reserve_expired_keeps_within_the_total_and_per_party_limits_counting_pending() -> None:
    async def exercise() -> None:
        state = await _expired_state(3)
        # ALICE has 2 pending of 3; BOB none. At most 4 in all: transfers first.
        negotiations, transfers = await state.reserve_expired(
            NOW, token_prefix="w:1:expiry:", limit=4, per_party_limit=3, pending={ALICE: 2}
        )
        reserved = [record.consumer for record, _token in (*transfers, *negotiations)]
        assert Counter(reserved) == {ALICE: 1, BOB: 3}
        assert [len(transfers), len(negotiations)] == [4, 0]
        tokens = [token for _record, token in (*transfers, *negotiations)]
        assert tokens == [f"w:1:expiry:{index}" for index in range(1, 5)]
        for record, token in transfers:
            assert record.pending_transition is None  # the pre-reservation snapshot
            assert (await state.transfer(record.provider_pid)).pending_transition == token
        # A second run reserves what is left, within its limits; the live process is never taken.
        negotiations, transfers = await state.reserve_expired(
            NOW, token_prefix="w:2:expiry:", limit=10, per_party_limit=3, pending={}
        )
        assert Counter(record.consumer for record, _token in (*transfers, *negotiations)) == {ALICE: 3, BOB: 3}
        assert len(transfers) == 2 and "live" not in {record.provider_pid for record, _token in negotiations}
        # One call reserving both kinds numbers its tokens on, from transfers to negotiations.
        assert [token for _record, token in (*transfers, *negotiations)] == [
            f"w:2:expiry:{index}" for index in range(1, 7)
        ]
        negotiations, transfers = await state.reserve_expired(
            NOW, token_prefix="w:3:expiry:", limit=10, per_party_limit=10, pending={}
        )
        assert transfers == () and [record.consumer for record, _token in negotiations] == [ALICE, ALICE]
        assert await state.reserve_expired(
            NOW, token_prefix="w:4:expiry:", limit=10, per_party_limit=10, pending={}
        ) == ((), ())
        # No room at all reserves nothing.
        state = await _expired_state(1)
        assert await state.reserve_expired(
            NOW, token_prefix="w:4:expiry:", limit=0, per_party_limit=10, pending={}
        ) == ((), ())
        assert await state.reserve_expired(
            NOW, token_prefix="w:5:expiry:", limit=10, per_party_limit=1, pending={ALICE: 1, BOB: 1}
        ) == ((), ())

    asyncio.run(exercise())


def test_evictions_keep_the_processes_the_caller_names() -> None:
    async def exercise() -> None:
        state = await _expired_state(1)
        keep: frozenset[tuple[ProcessKind, str]] = frozenset({("negotiation", "n-ice0"), ("transfer", "t-bob0")})
        removed, kept = await state.evict_expired(NOW, keep=keep | {("transfer", "unknown")})
        assert (removed, kept) == (2, keep)
        assert set(state._core._negotiations) == {"n-ice0", "live"} and set(state._core._transfers) == {"t-bob0"}
        assert await state.evict_expired(NOW) == (2, frozenset())

        state = DspState()
        terminated = replace(negotiation(), state="TERMINATED", terminal_at=NOW - timedelta(days=1))
        await state.create_negotiation(terminated, **NO_LIMITS)
        await state.get_or_create_transfer_for_consumer(
            replace(transfer(), state="COMPLETED", terminal_at=NOW - timedelta(days=1)), **NO_LIMITS
        )
        retention = {"terminal_retention": timedelta(hours=1), "agreement_retention": timedelta(hours=1)}
        keep = frozenset({("negotiation", "provider"), ("transfer", "transfer")})
        assert await state.evict_retained(NOW, **retention, keep=keep) == 0
        assert await state.evict_retained(NOW, **retention, keep=frozenset({("transfer", "transfer")})) == 1
        assert await state.evict_retained(NOW, **retention) == 1
        assert (state._core._negotiations, state._core._transfers) == ({}, {})

    asyncio.run(exercise())
