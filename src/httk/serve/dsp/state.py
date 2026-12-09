"""Locked, non-durable state repository for DSP negotiations and transfers."""

import asyncio
import hmac
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime

from .models import AgreementRecord, DeliveryStatus, NegotiationRecord, TransferRecord

_NEGOTIATION_TERMINAL = frozenset({"FINALIZED", "TERMINATED"})
_TRANSFER_TERMINAL = frozenset({"COMPLETED", "TERMINATED"})


class TransitionRejected(RuntimeError):
    """Report that a process is not in a state that admits the requested transition.

    The process may have a callback pending, be out of sync, or be in a state
    outside the transition's expected states.
    """


class DspState:
    """Own immutable DSP process snapshots behind one asynchronous lock.

    The repository is deliberately in-memory only. Callback transitions are
    reserved with a unique pending token while holding the lock, sent by the
    provider outside the lock, then committed only when the reservation still
    belongs to that callback.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._negotiations: dict[str, NegotiationRecord] = {}
        self._transfers: dict[str, TransferRecord] = {}
        self._transfers_by_consumer: dict[tuple[str, str], str] = {}
        self._agreements: dict[tuple[str, str], str] = {}
        self._data_credentials: dict[str, str] = {}
        self._next_token = 0

    async def create_negotiation(self, record: NegotiationRecord) -> NegotiationRecord:
        """Store a new negotiation process.

        :param record: Initial negotiation record to store.
        :return: Stored immutable snapshot.
        :raises ValueError: If its provider process identifier already exists.
        """
        async with self._lock:
            if record.provider_pid in self._negotiations:
                raise ValueError("negotiation providerPid already exists")
            self._negotiations[record.provider_pid] = record
            return record

    async def get_or_create_transfer_for_consumer(
        self,
        consumer: str,
        consumer_pid: str,
        create: Callable[[], TransferRecord],
    ) -> tuple[TransferRecord, bool]:
        """Atomically recover or construct one transfer for a party's consumer process ID.

        This is the only way a transfer is stored. Recovery is scoped to the
        party: two parties using the same consumer process identifier never see
        each other's transfer. ``create`` runs only when no existing process is
        found and is called while the lock is held. It must perform no I/O; this
        lets callers defer ID allocation until an idempotent retry is known to be
        new.

        :param consumer: Authenticated party identifier owning the transfer.
        :param consumer_pid: Consumer transfer-process identifier to recover.
        :param create: Zero-argument constructor for a new immutable record.
        :return: ``(record, True)`` when stored, otherwise the existing record
            and ``False``.
        :raises ValueError: If the constructed record conflicts or uses a different
            party or consumer PID.
        """
        async with self._lock:
            existing = self._transfers_by_consumer.get((consumer, consumer_pid))
            if existing is not None:
                return self._transfers[existing], False
            record = create()
            if record.consumer != consumer or record.consumer_pid != consumer_pid:
                raise ValueError("constructed transfer does not match the requested party and consumerPid")
            if record.provider_pid in self._transfers:
                raise ValueError("transfer providerPid already exists")
            self._transfers[record.provider_pid] = record
            self._transfers_by_consumer[(consumer, consumer_pid)] = record.provider_pid
            return record, True

    async def transfer_for_consumer(self, consumer: str, consumer_pid: str) -> TransferRecord | None:
        """Return a party's transfer identified by its consumer process ID.

        :param consumer: Authenticated party identifier owning the transfer.
        :param consumer_pid: Consumer transfer-process identifier.
        :return: Current immutable snapshot, or ``None`` when the party has none.
        """
        async with self._lock:
            provider_pid = self._transfers_by_consumer.get((consumer, consumer_pid))
            return None if provider_pid is None else self._transfers[provider_pid]

    async def negotiation(self, provider_pid: str) -> NegotiationRecord:
        """Return one negotiation snapshot.

        :param provider_pid: Provider process identifier to resolve.
        :return: Immutable negotiation snapshot.
        :raises KeyError: If no such process exists.
        """
        async with self._lock:
            return self._negotiations[provider_pid]

    async def transfer(self, provider_pid: str) -> TransferRecord:
        """Return one transfer snapshot.

        :param provider_pid: Provider transfer-process identifier to resolve.
        :return: Immutable transfer snapshot.
        :raises KeyError: If no such process exists.
        """
        async with self._lock:
            return self._transfers[provider_pid]

    async def agreement(self, consumer: str, agreement_id: str) -> tuple[AgreementRecord, str] | None:
        """Return a party's acknowledged agreement and its negotiation state.

        Agreements are indexed by the party that negotiated them, so another
        party's agreement is indistinguishable from an unknown one.

        :param consumer: Authenticated party identifier the agreement was made with.
        :param agreement_id: Agreement identifier to resolve.
        :return: Agreement record paired with its negotiation's current state, or
            ``None`` when the party has no such agreement.
        """
        async with self._lock:
            provider_pid = self._agreements.get((consumer, agreement_id))
            if provider_pid is None:
                return None
            record = self._negotiations[provider_pid]
            if record.agreement is None or record.agreement.id != agreement_id:
                return None
            return record.agreement, record.state

    async def expired(self, now: datetime) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Return the open processes whose consumer can no longer authenticate.

        A process is open when its state is not terminal; one with a callback in
        flight is left out until that callback settles.

        :param now: Aware current time; a consumer expiring at or before it has expired.
        :return: Provider process identifiers of such negotiations, then of such transfers.
        """

        def due(record: NegotiationRecord | TransferRecord, terminal: frozenset[str]) -> bool:
            return (
                record.consumer_expires_at is not None
                and record.consumer_expires_at <= now
                and record.state not in terminal
                and record.pending_transition is None
            )

        async with self._lock:
            return (
                tuple(pid for pid, record in self._negotiations.items() if due(record, _NEGOTIATION_TERMINAL)),
                tuple(pid for pid, record in self._transfers.items() if due(record, _TRANSFER_TERMINAL)),
            )

    async def reserve_negotiation(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        transition: str,
    ) -> tuple[NegotiationRecord, str]:
        """Reserve an outbound negotiation transition without holding the lock for I/O.

        :param provider_pid: Provider process identifier to transition.
        :param expected_states: States from which the transition is valid.
        :param transition: Descriptive local transition name.
        :return: Pre-transition snapshot and unique reservation token.
        :raises KeyError: If no such process exists.
        :raises TransitionRejected: If another callback is pending or the state is invalid.
        """
        async with self._lock:
            record = self._negotiations[provider_pid]
            self._assert_reservable(
                record.state,
                record.pending_transition,
                record.delivery,
                expected_states,
                allow_out_of_sync=transition == "termination",
            )
            token = self._new_token(transition)
            self._negotiations[provider_pid] = replace(record, pending_transition=token)
            return record, token

    async def reserve_transfer(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        transition: str,
        data_credential_sha256: str | None = None,
    ) -> tuple[TransferRecord, str]:
        """Reserve an outbound transfer transition without holding the lock for I/O.

        This is the only place a data credential is recorded.

        :param provider_pid: Provider transfer-process identifier to transition.
        :param expected_states: States from which the transition is valid.
        :param transition: Descriptive local transition name.
        :param data_credential_sha256: Digest of a data credential this
            transition carries, bound to this reservation as the pending
            credential. The transfer's previous credential keeps resolving
            until :meth:`commit_transfer` replaces it; :meth:`fail_transfer`
            and :meth:`release_transfer` drop the pending one instead.
        :return: Pre-transition snapshot and unique reservation token.
        :raises KeyError: If no such process exists.
        :raises TransitionRejected: If another callback is pending or the state is invalid.
        """
        async with self._lock:
            record = self._transfers[provider_pid]
            self._assert_reservable(
                record.state,
                record.pending_transition,
                record.delivery,
                expected_states,
                allow_out_of_sync=transition == "termination",
            )
            token = self._new_token(transition)
            if data_credential_sha256 is None:
                self._transfers[provider_pid] = replace(record, pending_transition=token)
                return record, token
            self._data_credentials[data_credential_sha256] = provider_pid
            self._transfers[provider_pid] = replace(
                record,
                pending_transition=token,
                pending_data_credential_sha256=data_credential_sha256,
                data_credential_reservation=token,
            )
            return record, token

    async def data_credential_transfer(self, data_credential_sha256: str) -> tuple[TransferRecord, bool] | None:
        """Return the transfer one of whose data credentials has this digest.

        :param data_credential_sha256: SHA-256 hex digest of a presented credential.
        :return: Snapshot of that transfer, paired with whether the digest is
            that of the credential of a start still being delivered rather than
            the acknowledged one; ``None`` when no credential has it.
        """
        async with self._lock:
            provider_pid = self._data_credentials.get(data_credential_sha256)
            if provider_pid is None:
                return None
            record = self._transfers[provider_pid]
            for stored, pending in (
                (record.pending_data_credential_sha256, True),
                (record.data_credential_sha256, False),
            ):
                if stored is not None and hmac.compare_digest(stored, data_credential_sha256):
                    return record, pending
            return None

    def _settle_credential(self, record: TransferRecord, token: str, *, acknowledged: bool) -> TransferRecord:
        """Promote or drop the pending data credential of a settled reservation, under the lock."""
        pending = record.pending_data_credential_sha256
        if record.data_credential_reservation != token or pending is None:
            return record
        if acknowledged:
            if record.data_credential_sha256 is not None:
                self._data_credentials.pop(record.data_credential_sha256, None)
            return replace(
                record,
                data_credential_sha256=pending,
                pending_data_credential_sha256=None,
                data_credential_reservation=None,
            )
        self._data_credentials.pop(pending, None)
        return replace(record, pending_data_credential_sha256=None, data_credential_reservation=None)

    async def release_transfer(self, provider_pid: str, token: str) -> bool:
        """End an outbound transfer reservation that changes nothing, as if it was never made.

        For a callback that is not a transition (a repeated start): the state and
        delivery health are kept, and a pending data credential is dropped.

        :param provider_pid: Provider transfer-process identifier to update.
        :param token: Reservation token returned by :meth:`reserve_transfer`.
        :return: Whether this reservation was still current and was released.
        """
        async with self._lock:
            record = self._transfers.get(provider_pid)
            if record is None or record.pending_transition != token:
                return False
            record = self._settle_credential(record, token, acknowledged=False)
            self._transfers[provider_pid] = replace(record, pending_transition=None)
            return True

    async def commit_negotiation(
        self,
        provider_pid: str,
        token: str,
        *,
        state: str,
        agreement: AgreementRecord | None,
    ) -> bool:
        """Commit an acknowledged negotiation callback when its token still matches.

        :param provider_pid: Provider process identifier to update.
        :param token: Reservation token returned by :meth:`reserve_negotiation`.
        :param state: Newly acknowledged DSP state.
        :param agreement: Agreement to store, if an agreement was acknowledged.
        :return: Whether this reservation was still current and was committed.
        """
        async with self._lock:
            record = self._negotiations.get(provider_pid)
            if record is None or record.pending_transition != token:
                return False
            self._negotiations[provider_pid] = replace(
                record,
                state=state,
                agreement=agreement if agreement is not None else record.agreement,
                pending_transition=None,
                delivery=DeliveryStatus(),
            )
            if agreement is not None:
                self._agreements[(record.consumer, agreement.id)] = provider_pid
            return True

    async def commit_transfer(self, provider_pid: str, token: str, *, state: str) -> bool:
        """Commit an acknowledged transfer callback when its token still matches.

        A data credential the callback carried replaces the transfer's previous one.

        :param provider_pid: Provider transfer-process identifier to update.
        :param token: Reservation token returned by :meth:`reserve_transfer`.
        :param state: Newly acknowledged DSP state.
        :return: Whether this reservation was still current and was committed.
        """
        async with self._lock:
            record = self._transfers.get(provider_pid)
            if record is None or record.pending_transition != token:
                return False
            record = self._settle_credential(record, token, acknowledged=True)
            self._transfers[provider_pid] = replace(
                record, state=state, pending_transition=None, delivery=DeliveryStatus()
            )
            return True

    async def fail_negotiation(
        self, provider_pid: str, token: str, *, detail: str, retries: int, state: str | None = None
    ) -> bool:
        """Record an unacknowledged negotiation callback failure.

        :param provider_pid: Provider process identifier to update.
        :param token: Reservation token returned by :meth:`reserve_negotiation`.
        :param detail: Safe callback failure detail.
        :param retries: Delivery attempts used for the failed callback.
        :param state: State to enter regardless, for a transition the provider
            makes without the peer's acknowledgement; by default the state is kept.
        :return: Whether this reservation was still current and was updated.
        """
        async with self._lock:
            record = self._negotiations.get(provider_pid)
            if record is None or record.pending_transition != token:
                return False
            self._negotiations[provider_pid] = replace(
                record,
                state=record.state if state is None else state,
                pending_transition=None,
                delivery=DeliveryStatus(last_error=detail, retry_count=retries, out_of_sync=True),
            )
            return True

    async def fail_transfer(
        self, provider_pid: str, token: str, *, detail: str, retries: int, state: str | None = None
    ) -> bool:
        """Record an unacknowledged transfer callback failure.

        A data credential the callback carried is dropped.

        :param provider_pid: Provider transfer-process identifier to update.
        :param token: Reservation token returned by :meth:`reserve_transfer`.
        :param detail: Safe callback failure detail.
        :param retries: Delivery attempts used for the failed callback.
        :param state: State to enter regardless, for a transition the provider
            makes without the peer's acknowledgement; by default the state is kept.
        :return: Whether this reservation was still current and was updated.
        """
        async with self._lock:
            record = self._transfers.get(provider_pid)
            if record is None or record.pending_transition != token:
                return False
            record = self._settle_credential(record, token, acknowledged=False)
            self._transfers[provider_pid] = replace(
                record,
                state=record.state if state is None else state,
                pending_transition=None,
                delivery=DeliveryStatus(last_error=detail, retry_count=retries, out_of_sync=True),
            )
            return True

    async def receive_negotiation(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        state: str,
        check: Callable[[NegotiationRecord], None] | None = None,
    ) -> NegotiationRecord:
        """Commit an inbound negotiation transition atomically.

        :param provider_pid: Provider process identifier to update.
        :param expected_states: States from which the inbound transition is valid.
        :param state: Newly received DSP state.
        :param check: Optional validation of the current snapshot, run under the
            lock after the transition is known to be valid; any exception it raises
            propagates and leaves the process unchanged. It blocks every other
            state operation while it runs, so it must be brief.
        :return: Updated immutable process snapshot.
        :raises KeyError: If no such process exists.
        :raises TransitionRejected: If another callback is pending or the state is invalid.
        """
        async with self._lock:
            record = self._negotiations[provider_pid]
            self._assert_reservable(
                record.state,
                record.pending_transition,
                record.delivery,
                expected_states,
                allow_out_of_sync=state == "TERMINATED",
            )
            if check is not None:
                check(record)
            updated = replace(
                record, state=state, delivery=DeliveryStatus() if state == "TERMINATED" else record.delivery
            )
            self._negotiations[provider_pid] = updated
            return updated

    async def receive_transfer(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        state: str,
        check: Callable[[TransferRecord], None] | None = None,
    ) -> TransferRecord:
        """Commit an inbound transfer transition atomically.

        :param provider_pid: Provider transfer-process identifier to update.
        :param expected_states: States from which the inbound transition is valid.
        :param state: Newly received DSP state.
        :param check: Optional validation of the current snapshot, run under the
            lock after the transition is known to be valid; any exception it raises
            propagates and leaves the process unchanged. It blocks every other
            state operation while it runs, so it must be brief.
        :return: Updated immutable process snapshot.
        :raises KeyError: If no such process exists.
        :raises TransitionRejected: If another callback is pending or the state is invalid.
        """
        async with self._lock:
            record = self._transfers[provider_pid]
            self._assert_reservable(
                record.state,
                record.pending_transition,
                record.delivery,
                expected_states,
                allow_out_of_sync=state == "TERMINATED",
            )
            if check is not None:
                check(record)
            updated = replace(
                record, state=state, delivery=DeliveryStatus() if state == "TERMINATED" else record.delivery
            )
            self._transfers[provider_pid] = updated
            return updated

    def _new_token(self, transition: str) -> str:
        """Return a unique local token while the repository lock is held."""
        self._next_token += 1
        return f"{transition}:{self._next_token}"

    @staticmethod
    def _assert_reservable(
        state: str,
        pending: str | None,
        delivery: DeliveryStatus,
        expected_states: frozenset[str],
        *,
        allow_out_of_sync: bool,
    ) -> None:
        """Raise a stable local failure for pending or illegal transitions."""
        if pending is not None:
            raise TransitionRejected("a callback transition is already pending")
        if delivery.out_of_sync and not allow_out_of_sync:
            raise TransitionRejected("process is out of sync; termination is required")
        if state not in expected_states:
            raise TransitionRejected(f"transition is invalid from state {state}")


__all__ = ["DspState", "TransitionRejected"]
