"""Locked, non-durable state repository for DSP negotiations and transfers."""

import asyncio
import hmac
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta

from .errors import ProcessKind
from .models import AgreementRecord, DeliveryStatus, NegotiationRecord, TransferRecord

_NEGOTIATION_TERMINAL = frozenset({"FINALIZED", "TERMINATED"})
_TRANSFER_TERMINAL = frozenset({"COMPLETED", "TERMINATED"})


class TransitionRejected(RuntimeError):
    """Report that a process is not in a state that admits the requested transition.

    The process may have a callback pending, be out of sync, or be in a state
    outside the transition's expected states.
    """


class ProcessLimitReached(RuntimeError):
    """Report that storing a new process would exceed a process limit; nothing was stored."""


class DspState:
    """Own immutable DSP process snapshots behind one asynchronous lock.

    The repository is deliberately in-memory only. Callback transitions are
    reserved with a unique pending token while holding the lock, sent by the
    provider outside the lock, then committed only when the reservation still
    belongs to that callback.

    A process entering a terminal state (``FINALIZED`` or ``TERMINATED`` for a
    negotiation, ``COMPLETED`` or ``TERMINATED`` for a transfer) records the
    ``now`` its settlement is given as its ``terminal_at``; the repository
    reads no clock. Records stay until :meth:`evict` or one of the bulk
    evictions removes them, together with every index entry pointing at them.

    :param processes_per_party: Most records (negotiations and transfers, in
        any state) one party may hold, or ``None`` for no bound.
    :param processes: Most records in total, or ``None`` for no bound.
    """

    def __init__(self, *, processes_per_party: int | None = None, processes: int | None = None) -> None:
        self._lock = asyncio.Lock()
        self._processes_per_party = processes_per_party
        self._processes = processes
        self._negotiations: dict[str, NegotiationRecord] = {}
        self._transfers: dict[str, TransferRecord] = {}
        self._transfers_by_consumer: dict[tuple[str, str], str] = {}
        self._agreements: dict[tuple[str, str], str] = {}
        self._data_credentials: dict[str, str] = {}
        self._records_by_party: dict[str, int] = {}
        self._next_token = 0

    def _check_room(self, consumer: str) -> None:
        """Raise :class:`ProcessLimitReached` unless one more record of ``consumer`` fits, under the lock."""
        if self._processes is not None and len(self._negotiations) + len(self._transfers) >= self._processes:
            raise ProcessLimitReached("the provider holds its limit of processes")
        if self._processes_per_party is not None and self._records_by_party.get(consumer, 0) >= (
            self._processes_per_party
        ):
            raise ProcessLimitReached("the party holds its limit of processes")

    def _count(self, consumer: str, delta: int) -> None:
        """Adjust the number of records ``consumer`` holds, dropping the entry at zero, under the lock."""
        count = self._records_by_party.get(consumer, 0) + delta
        if count:
            self._records_by_party[consumer] = count
        else:
            self._records_by_party.pop(consumer, None)

    @staticmethod
    def _terminal_at(
        record: NegotiationRecord | TransferRecord, state: str, terminal: frozenset[str], now: datetime | None
    ) -> datetime | None:
        """Return ``terminal_at`` for ``record`` entering ``state``: ``now`` on entry to a terminal state."""
        if state in terminal and record.terminal_at is None:
            return now
        return record.terminal_at

    async def create_negotiation(
        self, record: NegotiationRecord, *, admit: Callable[[], None] | None = None
    ) -> NegotiationRecord:
        """Store a new negotiation process.

        :param record: Initial negotiation record to store.
        :param admit: Optional check run under the lock once the record is known
            to fit, just before it is stored; any exception it raises
            propagates and nothing is stored. It must be brief and perform no I/O.
        :return: Stored immutable snapshot.
        :raises ValueError: If its provider process identifier already exists.
        :raises ProcessLimitReached: If the party, or the repository, already
            holds its limit of records.
        """
        async with self._lock:
            if record.provider_pid in self._negotiations:
                raise ValueError("negotiation providerPid already exists")
            self._check_room(record.consumer)
            if admit is not None:
                admit()
            self._negotiations[record.provider_pid] = record
            self._count(record.consumer, 1)
            return record

    async def get_or_create_transfer_for_consumer(
        self,
        consumer: str,
        consumer_pid: str,
        create: Callable[[], TransferRecord],
        *,
        admit: Callable[[], None] | None = None,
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
        :param admit: Optional check run under the lock only for a new record,
            once it is known to fit, just before it is stored; any exception it
            raises propagates and nothing is stored. It must be brief and
            perform no I/O.
        :return: ``(record, True)`` when stored, otherwise the existing record
            and ``False``.
        :raises ValueError: If the constructed record conflicts or uses a different
            party or consumer PID.
        :raises ProcessLimitReached: If a new record is needed and the party, or
            the repository, already holds its limit of records; an existing
            record is recovered whatever the limits.
        """
        async with self._lock:
            existing = self._transfers_by_consumer.get((consumer, consumer_pid))
            if existing is not None:
                return self._transfers[existing], False
            self._check_room(consumer)
            record = create()
            if record.consumer != consumer or record.consumer_pid != consumer_pid:
                raise ValueError("constructed transfer does not match the requested party and consumerPid")
            if record.provider_pid in self._transfers:
                raise ValueError("transfer providerPid already exists")
            if admit is not None:
                admit()
            self._transfers[record.provider_pid] = record
            self._transfers_by_consumer[(consumer, consumer_pid)] = record.provider_pid
            self._count(consumer, 1)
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

    async def reserve_expired(
        self, now: datetime, *, admit: Callable[[str], bool] | None = None
    ) -> tuple[tuple[tuple[NegotiationRecord, str], ...], tuple[tuple[TransferRecord, str], ...]]:
        """Reserve the termination of the open processes whose consumer can no longer authenticate.

        Of the processes :meth:`expired` reports, transfers first, each one that
        ``admit`` accepts is reserved, in one hold of the lock, with a unique
        ``termination`` token, so that it can make no other transition until
        the reservation settles.

        :param now: Aware current time; a consumer expiring at or before it has expired.
        :param admit: Optional check run under the lock with a process's party
            just before the process is reserved; a process it refuses is left
            as it is. It must be brief and perform no I/O.
        :return: Pre-reservation snapshots and tokens of such negotiations, then of such transfers.
        """

        def due(record: NegotiationRecord | TransferRecord, terminal: frozenset[str]) -> bool:
            return (
                record.consumer_expires_at is not None
                and record.consumer_expires_at <= now
                and record.state not in terminal
                and record.pending_transition is None
                and (admit is None or admit(record.consumer))
            )

        async with self._lock:
            transfers: list[tuple[TransferRecord, str]] = []
            for pid, transfer in self._transfers.items():
                if due(transfer, _TRANSFER_TERMINAL):
                    token = self._new_token("termination")
                    self._transfers[pid] = replace(transfer, pending_transition=token)
                    transfers.append((transfer, token))
            negotiations: list[tuple[NegotiationRecord, str]] = []
            for pid, record in self._negotiations.items():
                if due(record, _NEGOTIATION_TERMINAL):
                    token = self._new_token("termination")
                    self._negotiations[pid] = replace(record, pending_transition=token)
                    negotiations.append((record, token))
            return tuple(negotiations), tuple(transfers)

    def _evict(self, kind: ProcessKind, provider_pid: str) -> bool:
        """Remove one record and every index entry pointing at it, under the lock."""
        if kind == "negotiation":
            negotiation = self._negotiations.pop(provider_pid, None)
            if negotiation is None:
                return False
            if negotiation.agreement is not None:
                key = (negotiation.consumer, negotiation.agreement.id)
                if self._agreements.get(key) == provider_pid:
                    del self._agreements[key]
            self._count(negotiation.consumer, -1)
            return True
        transfer = self._transfers.pop(provider_pid, None)
        if transfer is None:
            return False
        key = (transfer.consumer, transfer.consumer_pid)
        if self._transfers_by_consumer.get(key) == provider_pid:
            del self._transfers_by_consumer[key]
        for digest in (transfer.data_credential_sha256, transfer.pending_data_credential_sha256):
            if digest is not None and self._data_credentials.get(digest) == provider_pid:
                del self._data_credentials[digest]
        self._count(transfer.consumer, -1)
        return True

    async def evict(self, record: NegotiationRecord | TransferRecord) -> bool:
        """Remove a process and every index entry pointing at it.

        For a negotiation these are its agreement's entry; for a transfer its
        party's consumer process identifier entry (its idempotency key) and the
        digests of its current and pending data credentials. The process is
        looked up by its provider process identifier, so any snapshot of it
        will do. Afterwards the process, its agreement and its credentials are
        unknown, as if they had never existed.

        :param record: Snapshot of the negotiation or transfer to remove.
        :return: Whether the process existed and was removed.
        """
        kind: ProcessKind = "negotiation" if isinstance(record, NegotiationRecord) else "transfer"
        async with self._lock:
            return self._evict(kind, record.provider_pid)

    async def evict_expired(
        self, cutoff: datetime, *, busy: Callable[[ProcessKind, str], bool] | None = None
    ) -> tuple[int, frozenset[tuple[ProcessKind, str]]]:
        """Remove every process, in any state, whose consumer expired at or before ``cutoff``, as :meth:`evict` does.

        Finding and removing the processes take one hold of the lock. A process
        that ``busy`` reports is kept and returned instead, so that the caller
        can settle what keeps it busy and call again.

        :param cutoff: Aware time.
        :param busy: Optional check, run under the lock with a process's kind
            and provider process identifier, of whether something outside the
            repository still uses the process. It must be brief and perform no I/O.
        :return: Number of processes removed, and the ``(kind, providerPid)``
            keys of the processes kept because they are busy.
        """

        def gone(record: NegotiationRecord | TransferRecord) -> bool:
            return record.consumer_expires_at is not None and record.consumer_expires_at <= cutoff

        async with self._lock:
            found: list[tuple[ProcessKind, str]] = [
                ("negotiation", pid) for pid, record in self._negotiations.items() if gone(record)
            ]
            found.extend(("transfer", pid) for pid, record in self._transfers.items() if gone(record))
            kept = frozenset(key for key in found if busy is not None and busy(*key))
            removed = sum(self._evict(*key) for key in found if key not in kept)
            return removed, kept

    async def evict_retained(
        self,
        now: datetime,
        *,
        terminal_retention: timedelta,
        agreement_retention: timedelta,
        busy: Callable[[ProcessKind, str], bool] | None = None,
    ) -> int:
        """Remove the terminal processes that their retention no longer keeps, as :meth:`evict` does.

        Removed, in one hold of the lock:

        - a ``TERMINATED`` negotiation, and a ``COMPLETED`` or ``TERMINATED``
          transfer, terminal for at least ``terminal_retention``;
        - a ``FINALIZED`` negotiation, with its agreement, once its consumer
          has expired (at or before ``now``), or, for a consumer that never
          expires, finalized for at least ``agreement_retention``.

        A process with a callback reservation, or that ``busy`` reports, is
        never removed, nor a negotiation whose agreement a transfer that is not
        terminal still uses. A terminal process whose settlement had no time
        to record (``terminal_at`` is ``None``) gets ``now`` as its
        ``terminal_at`` instead, so its retention runs from then.

        :param now: Aware current time.
        :param terminal_retention: How long terminated and completed processes are retained.
        :param agreement_retention: How long a finalized negotiation of a
            consumer that never expires is retained.
        :param busy: Optional check, run under the lock with a process's kind
            and provider process identifier, of whether something outside the
            repository still uses the process. It must be brief and perform no I/O.
        :return: Number of processes removed.
        """

        def aged(record: NegotiationRecord | TransferRecord, retention: timedelta) -> bool:
            return record.terminal_at is not None and record.terminal_at + retention <= now

        def kept(kind: ProcessKind, pid: str) -> bool:
            return busy is not None and busy(kind, pid)

        async with self._lock:
            for pid, record in self._negotiations.items():
                if record.state in _NEGOTIATION_TERMINAL and record.terminal_at is None:
                    self._negotiations[pid] = replace(record, terminal_at=now)
            for pid, transfer in self._transfers.items():
                if transfer.state in _TRANSFER_TERMINAL and transfer.terminal_at is None:
                    self._transfers[pid] = replace(transfer, terminal_at=now)
            used = {
                (transfer.consumer, transfer.agreement_id)
                for transfer in self._transfers.values()
                if transfer.state not in _TRANSFER_TERMINAL
            }
            negotiations: list[str] = []
            for pid, record in self._negotiations.items():
                if record.pending_transition is not None or kept("negotiation", pid):
                    continue
                if record.agreement is not None and (record.consumer, record.agreement.id) in used:
                    continue
                if record.state == "TERMINATED":
                    due = aged(record, terminal_retention)
                elif record.state == "FINALIZED":
                    expires = record.consumer_expires_at
                    due = expires <= now if expires is not None else aged(record, agreement_retention)
                else:
                    due = False
                if due:
                    negotiations.append(pid)
            transfers = [
                pid
                for pid, transfer in self._transfers.items()
                if transfer.state in _TRANSFER_TERMINAL
                and transfer.pending_transition is None
                and not kept("transfer", pid)
                and aged(transfer, terminal_retention)
            ]
            removed = sum(self._evict("negotiation", pid) for pid in negotiations)
            return removed + sum(self._evict("transfer", pid) for pid in transfers)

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

    async def release_negotiation(self, provider_pid: str, token: str) -> bool:
        """End an outbound negotiation reservation that changes nothing, as if it was never made.

        For a callback that was never attempted: the state and delivery health are kept.

        :param provider_pid: Provider process identifier to update.
        :param token: Reservation token returned by :meth:`reserve_negotiation`.
        :return: Whether this reservation was still current and was released.
        """
        async with self._lock:
            record = self._negotiations.get(provider_pid)
            if record is None or record.pending_transition != token:
                return False
            self._negotiations[provider_pid] = replace(record, pending_transition=None)
            return True

    async def commit_negotiation(
        self,
        provider_pid: str,
        token: str,
        *,
        state: str,
        agreement: AgreementRecord | None,
        now: datetime | None = None,
    ) -> bool:
        """Commit an acknowledged negotiation callback when its token still matches.

        :param provider_pid: Provider process identifier to update.
        :param token: Reservation token returned by :meth:`reserve_negotiation`.
        :param state: Newly acknowledged DSP state.
        :param agreement: Agreement to store, if an agreement was acknowledged.
        :param now: Aware time of the settlement, recorded as ``terminal_at``
            when the process enters a terminal state; ``None`` leaves it unset.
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
                terminal_at=self._terminal_at(record, state, _NEGOTIATION_TERMINAL, now),
            )
            if agreement is not None:
                self._agreements[(record.consumer, agreement.id)] = provider_pid
            return True

    async def commit_transfer(self, provider_pid: str, token: str, *, state: str, now: datetime | None = None) -> bool:
        """Commit an acknowledged transfer callback when its token still matches.

        A data credential the callback carried replaces the transfer's previous one.

        :param provider_pid: Provider transfer-process identifier to update.
        :param token: Reservation token returned by :meth:`reserve_transfer`.
        :param state: Newly acknowledged DSP state.
        :param now: Aware time of the settlement, recorded as ``terminal_at``
            when the process enters a terminal state; ``None`` leaves it unset.
        :return: Whether this reservation was still current and was committed.
        """
        async with self._lock:
            record = self._transfers.get(provider_pid)
            if record is None or record.pending_transition != token:
                return False
            terminal_at = self._terminal_at(record, state, _TRANSFER_TERMINAL, now)
            record = self._settle_credential(record, token, acknowledged=True)
            self._transfers[provider_pid] = replace(
                record, state=state, pending_transition=None, delivery=DeliveryStatus(), terminal_at=terminal_at
            )
            return True

    async def fail_negotiation(
        self,
        provider_pid: str,
        token: str,
        *,
        detail: str,
        retries: int,
        state: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Record an unacknowledged negotiation callback failure.

        :param provider_pid: Provider process identifier to update.
        :param token: Reservation token returned by :meth:`reserve_negotiation`.
        :param detail: Safe callback failure detail.
        :param retries: Delivery attempts used for the failed callback.
        :param state: State to enter regardless, for a transition the provider
            makes without the peer's acknowledgement; by default the state is kept.
        :param now: Aware time of the settlement, recorded as ``terminal_at``
            when the process enters a terminal state; ``None`` leaves it unset.
        :return: Whether this reservation was still current and was updated.
        """
        async with self._lock:
            record = self._negotiations.get(provider_pid)
            if record is None or record.pending_transition != token:
                return False
            new_state = record.state if state is None else state
            self._negotiations[provider_pid] = replace(
                record,
                state=new_state,
                pending_transition=None,
                delivery=DeliveryStatus(last_error=detail, retry_count=retries, out_of_sync=True),
                terminal_at=self._terminal_at(record, new_state, _NEGOTIATION_TERMINAL, now),
            )
            return True

    async def fail_transfer(
        self,
        provider_pid: str,
        token: str,
        *,
        detail: str,
        retries: int,
        state: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Record an unacknowledged transfer callback failure.

        A data credential the callback carried is dropped.

        :param provider_pid: Provider transfer-process identifier to update.
        :param token: Reservation token returned by :meth:`reserve_transfer`.
        :param detail: Safe callback failure detail.
        :param retries: Delivery attempts used for the failed callback.
        :param state: State to enter regardless, for a transition the provider
            makes without the peer's acknowledgement; by default the state is kept.
        :param now: Aware time of the settlement, recorded as ``terminal_at``
            when the process enters a terminal state; ``None`` leaves it unset.
        :return: Whether this reservation was still current and was updated.
        """
        async with self._lock:
            record = self._transfers.get(provider_pid)
            if record is None or record.pending_transition != token:
                return False
            new_state = record.state if state is None else state
            terminal_at = self._terminal_at(record, new_state, _TRANSFER_TERMINAL, now)
            record = self._settle_credential(record, token, acknowledged=False)
            self._transfers[provider_pid] = replace(
                record,
                state=new_state,
                pending_transition=None,
                delivery=DeliveryStatus(last_error=detail, retry_count=retries, out_of_sync=True),
                terminal_at=terminal_at,
            )
            return True

    async def receive_negotiation(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        state: str,
        check: Callable[[NegotiationRecord], None] | None = None,
        now: datetime | None = None,
    ) -> NegotiationRecord:
        """Commit an inbound negotiation transition atomically.

        :param provider_pid: Provider process identifier to update.
        :param expected_states: States from which the inbound transition is valid.
        :param state: Newly received DSP state.
        :param check: Optional validation of the current snapshot, run under the
            lock after the transition is known to be valid; any exception it raises
            propagates and leaves the process unchanged. It blocks every other
            state operation while it runs, so it must be brief.
        :param now: Aware time of the settlement, recorded as ``terminal_at``
            when the process enters a terminal state; ``None`` leaves it unset.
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
                record,
                state=state,
                delivery=DeliveryStatus() if state == "TERMINATED" else record.delivery,
                terminal_at=self._terminal_at(record, state, _NEGOTIATION_TERMINAL, now),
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
        now: datetime | None = None,
    ) -> TransferRecord:
        """Commit an inbound transfer transition atomically.

        :param provider_pid: Provider transfer-process identifier to update.
        :param expected_states: States from which the inbound transition is valid.
        :param state: Newly received DSP state.
        :param check: Optional validation of the current snapshot, run under the
            lock after the transition is known to be valid; any exception it raises
            propagates and leaves the process unchanged. It blocks every other
            state operation while it runs, so it must be brief.
        :param now: Aware time of the settlement, recorded as ``terminal_at``
            when the process enters a terminal state; ``None`` leaves it unset.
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
                record,
                state=state,
                delivery=DeliveryStatus() if state == "TERMINATED" else record.delivery,
                terminal_at=self._terminal_at(record, state, _TRANSFER_TERMINAL, now),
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


__all__ = ["DspState", "ProcessLimitReached", "TransitionRejected"]
