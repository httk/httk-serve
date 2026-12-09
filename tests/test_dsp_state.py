"""Tests for locked DSP process snapshots and reservation commits."""

import asyncio
from dataclasses import replace

import pytest

from httk.serve.dsp import NegotiationRecord, TransferRecord, TransitionRejected
from httk.serve.dsp.models import AgreementRecord, freeze_json
from httk.serve.dsp.state import DspState

ALICE = "urn:example:party:alice"
BOB = "urn:example:party:bob"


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
        await state.create_negotiation(negotiation())
        record, token = await state.reserve_negotiation(
            "provider", expected_states=frozenset({"REQUESTED"}), transition="offer"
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
            state.get_or_create_transfer_for_consumer(ALICE, first.consumer_pid, lambda: first),
            state.get_or_create_transfer_for_consumer(ALICE, second.consumer_pid, lambda: second),
        )
        stored = [record for record, created in received if created]
        recovered = [record for record, created in received if not created]
        assert len(stored) == len(recovered) == 1
        assert stored[0].provider_pid == recovered[0].provider_pid

    asyncio.run(exercise())


def test_transfer_idempotency_is_scoped_to_the_party() -> None:
    """Two parties may use the same consumer process ID without seeing each other's transfer."""

    async def exercise() -> None:
        state = DspState()
        alices, created = await state.get_or_create_transfer_for_consumer(
            ALICE, "consumer-transfer", lambda: transfer("alice")
        )
        assert created
        assert await state.transfer_for_consumer(BOB, "consumer-transfer") is None
        bobs, created = await state.get_or_create_transfer_for_consumer(
            BOB, "consumer-transfer", lambda: transfer("bob", BOB)
        )
        assert created and bobs.provider_pid != alices.provider_pid
        assert await state.transfer_for_consumer(ALICE, "consumer-transfer") == alices
        with pytest.raises(ValueError, match="does not match"):
            await state.get_or_create_transfer_for_consumer(ALICE, "other", lambda: transfer("third"))
        with pytest.raises(ValueError, match="does not match"):
            await state.get_or_create_transfer_for_consumer(BOB, "fresh", lambda: transfer("fourth", ALICE))
        duplicate = replace(alices, consumer_pid="consumer-transfer-2")
        with pytest.raises(ValueError, match="already exists"):
            await state.get_or_create_transfer_for_consumer(ALICE, "consumer-transfer-2", lambda: duplicate)

    asyncio.run(exercise())


def test_agreements_resolve_only_for_the_party_that_negotiated_them() -> None:
    """An acknowledged agreement is indexed by its negotiating party; others see none."""

    async def exercise() -> None:
        state = DspState()
        record = negotiation()
        await state.create_negotiation(record)
        _snapshot, token = await state.reserve_negotiation(
            "provider", expected_states=frozenset({"REQUESTED"}), transition="agreement"
        )
        agreement = AgreementRecord("urn:uuid:agreement", record.policy, "dataset", "provider", ALICE, "2026")
        assert await state.agreement(ALICE, agreement.id) is None
        assert await state.commit_negotiation("provider", token, state="AGREED", agreement=agreement)
        assert await state.agreement(ALICE, agreement.id) == (agreement, "AGREED")
        assert await state.agreement(BOB, agreement.id) is None
        assert await state.agreement(ALICE, "urn:uuid:other") is None

    asyncio.run(exercise())


def test_transition_failures_are_typed_and_checks_run_under_the_lock() -> None:
    """Rejected transitions raise TransitionRejected; a failing check leaves the process unchanged."""

    async def exercise() -> None:
        state = DspState()
        await state.create_negotiation(negotiation())
        with pytest.raises(TransitionRejected, match="invalid from state REQUESTED"):
            await state.receive_negotiation("provider", expected_states=frozenset({"AGREED"}), state="VERIFIED")
        seen: list[str] = []

        def refuse(snapshot: NegotiationRecord) -> None:
            seen.append(snapshot.state)
            raise LookupError("refused")

        with pytest.raises(LookupError, match="refused"):
            await state.receive_negotiation(
                "provider", expected_states=frozenset({"REQUESTED"}), state="TERMINATED", check=refuse
            )
        assert seen == ["REQUESTED"]
        assert (await state.negotiation("provider")).state == "REQUESTED"
        # The check does not run for a transition that is invalid anyway.
        with pytest.raises(TransitionRejected):
            await state.receive_negotiation(
                "provider", expected_states=frozenset({"AGREED"}), state="VERIFIED", check=refuse
            )
        assert seen == ["REQUESTED"]
        updated = await state.receive_negotiation(
            "provider",
            expected_states=frozenset({"REQUESTED"}),
            state="TERMINATED",
            check=lambda snapshot: seen.append(snapshot.state),
        )
        assert updated.state == "TERMINATED"

    asyncio.run(exercise())


def test_out_of_sync_transfer_allows_only_termination_recovery() -> None:
    """An unacknowledged callback blocks normal transfer actions until termination is acknowledged."""

    async def exercise() -> None:
        state = DspState()
        await state.get_or_create_transfer_for_consumer(ALICE, "consumer-transfer", transfer)
        _record, token = await state.reserve_transfer(
            "transfer", expected_states=frozenset({"REQUESTED"}), transition="start"
        )
        assert await state.fail_transfer("transfer", token, detail="acknowledgement lost", retries=2)
        with pytest.raises(TransitionRejected, match="out of sync"):
            await state.reserve_transfer("transfer", expected_states=frozenset({"REQUESTED"}), transition="start")
        _record, termination = await state.reserve_transfer(
            "transfer", expected_states=frozenset({"REQUESTED"}), transition="termination"
        )
        assert await state.commit_transfer("transfer", termination, state="TERMINATED")
        assert (await state.transfer("transfer")).delivery.out_of_sync is False

    asyncio.run(exercise())


def test_a_start_credential_is_promoted_on_commit_and_dropped_on_failure_or_release() -> None:
    """The index follows the reservation: commit replaces the old digest, fail and release drop the new one."""

    async def exercise() -> None:
        state = DspState()
        await state.get_or_create_transfer_for_consumer(ALICE, "consumer-transfer", transfer)
        started = frozenset({"REQUESTED", "STARTED"})
        _record, token = await state.reserve_transfer(
            "transfer", expected_states=started, transition="start", data_credential_sha256="a" * 64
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
                "transfer", expected_states=started, transition="start", data_credential_sha256="b" * 64
            )
            assert await state.data_credential_transfer("a" * 64) is not None  # the old one stays until commit
            assert await state.data_credential_transfer("b" * 64) is not None
            if settle == "commit":
                assert await state.commit_transfer("transfer", token, state="STARTED")
                assert await state.data_credential_transfer("a" * 64) is None
                assert (await state.transfer("transfer")).data_credential_sha256 == "b" * 64
                # Restore the first credential for the next round.
                _record, token = await state.reserve_transfer(
                    "transfer", expected_states=started, transition="start", data_credential_sha256="a" * 64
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
            assert set(state._data_credentials) == {"a" * 64}
            if settle == "fail":
                state._transfers["transfer"] = replace(record, delivery=type(record.delivery)())

    asyncio.run(exercise())


def test_a_transition_without_a_credential_leaves_the_credentials_alone() -> None:
    async def exercise() -> None:
        state = DspState()
        await state.get_or_create_transfer_for_consumer(ALICE, "consumer-transfer", transfer)
        _record, token = await state.reserve_transfer(
            "transfer", expected_states=frozenset({"REQUESTED"}), transition="start", data_credential_sha256="a" * 64
        )
        assert await state.commit_transfer("transfer", token, state="STARTED")
        before = await state.transfer("transfer")
        for settle in ("commit", "fail", "release"):
            _record, token = await state.reserve_transfer(
                "transfer", expected_states=frozenset({"STARTED"}), transition="suspension"
            )
            assert (await state.transfer("transfer")).data_credential_reservation is None
            if settle == "commit":
                assert await state.commit_transfer("transfer", token, state="STARTED")
            elif settle == "fail":
                assert await state.fail_transfer("transfer", token, detail="failed", retries=1)
                state._transfers["transfer"] = replace(
                    await state.transfer("transfer"), delivery=type(before.delivery)()
                )
            else:
                assert await state.release_transfer("transfer", token)
            after = await state.transfer("transfer")
            assert (after.data_credential_sha256, after.pending_data_credential_sha256) == ("a" * 64, None)
            assert set(state._data_credentials) == {"a" * 64}
        assert await state.data_credential_transfer("a" * 64) is not None
        assert await state.data_credential_transfer("b" * 64) is None

    asyncio.run(exercise())
