"""State handlers holding DSP negotiations and transfers, and the in-memory implementation."""

import hmac
import os
import select
import threading
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from enum import Enum

from .errors import ProcessKind
from .models import AgreementRecord, DeliveryStatus, NegotiationRecord, TransferRecord

_NEGOTIATION_TERMINAL = frozenset({"FINALIZED", "TERMINATED"})
_TRANSFER_TERMINAL = frozenset({"COMPLETED", "TERMINATED"})


class TransitionRejected(RuntimeError):
    """Report that a process is not in a state that admits the requested transition.

    The process may have a callback pending, be out of sync, or be in a state
    outside the transition's expected states.
    """


class _CallbackPending(TransitionRejected):
    """Report that a callback transition of the process is pending, a refusal that may clear once it settles.

    ``assert_transition`` raises it, and it crosses a state manager with
    its type, so that the provider can wait out a consumer message it refuses.
    """


class ProcessLimitReached(RuntimeError):
    """Report that storing a new process would exceed a process limit; nothing was stored."""


class _ProviderMismatch(ValueError):
    """Report that a worker of one provider registers on state bound to another provider."""


class ClaimUnchanged(Enum):
    """Marker for the ``claim`` argument of a failure or release that leaves the process's claim as it is.

    Its only member, :attr:`UNCHANGED`, is the default: a manual operation
    never touches the claim another step holds.
    """

    UNCHANGED = "unchanged"
    """Keep the claim the process holds."""


def assert_transition(
    record: NegotiationRecord | TransferRecord, expected_states: frozenset[str], *, allow_out_of_sync: bool
) -> None:
    """Require that a process snapshot admits a transition from one of ``expected_states``.

    A pending callback is reported first, then an out-of-sync delivery, then a
    state outside ``expected_states``.

    :param record: Process snapshot to test.
    :param expected_states: States from which the transition is valid.
    :param allow_out_of_sync: Whether a process whose delivery is out of sync
        admits the transition, as a termination does.
    :raises TransitionRejected: If a callback is pending, the process is out of
        sync and that is not allowed, or its state is not expected.
    """
    if record.pending_transition is not None:
        raise _CallbackPending("a callback transition is already pending")
    if record.delivery.out_of_sync and not allow_out_of_sync:
        raise TransitionRejected("process is out of sync; termination is required")
    if record.state not in expected_states:
        raise TransitionRejected(f"transition is invalid from state {record.state}")


_RELEASED_PURPOSES = frozenset({"repeat-start", "expiry"})
"""Purposes of the orphaned reservations recovery releases; it fails every other one, keeping the state."""

_LOST_DETAIL = "the worker delivering the callback was lost"


def _worker_of(token: str) -> str:
    """Return the worker a claim or reservation token names: its text before the first ``:``."""
    return token.partition(":")[0]


def _action_of(token: str) -> str:
    """Return the action or purpose a claim or reservation token names: its text after the last ``:``."""
    return token.rpartition(":")[2]


def _counter_of(token: str) -> int | None:
    """Return the counter of a ``worker:counter:...`` token, or ``None`` when it has none."""
    parts = token.split(":", 2)
    if len(parts) < 3 or not (parts[1].isascii() and parts[1].isdigit()):
        return None
    return int(parts[1])


def _claim_after(state: str, terminal: frozenset[str], claim: str | None) -> str | None:
    """Return ``claim``, or ``None`` for a process in a terminal state, which never holds a claim."""
    return None if state in terminal else claim


def _check_claim(record: NegotiationRecord | TransferRecord, claim: str | None) -> None:
    """Refuse an automatic step's reservation unless the process still holds the step's claim."""
    if claim is not None and record.claim != claim:
        raise TransitionRejected("the automatic step no longer holds its claim on the process")


def _void_due(record: NegotiationRecord, state: str) -> bool:
    """Return ``void_due`` for ``record`` entering ``state``: set on entry to ``TERMINATED`` of a possibly stored agreement."""
    return record.void_due or (
        state == "TERMINATED"
        and record.state != "TERMINATED"
        and record.finalization_attempted
        and record.agreement_durable
    )


def _valid(record: NegotiationRecord) -> bool:
    """Return whether a negotiation's agreement binds the provider: finalized, or verified once finalization was attempted."""
    return record.state == "FINALIZED" or (record.state == "VERIFIED" and record.finalization_attempted)


def _terminal_at(
    record: NegotiationRecord | TransferRecord, state: str, terminal: frozenset[str], now: datetime | None
) -> datetime | None:
    """Return ``terminal_at`` for ``record`` entering ``state``: ``now`` on entry to a terminal state."""
    if state in terminal and record.terminal_at is None:
        return now
    return record.terminal_at


class _MemoryStateCore:
    """Hold the process records in dictionaries; every method is one synchronous step under one thread lock.

    The methods are those of :class:`DspStateHandler`, documented there.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._negotiations: dict[str, NegotiationRecord] = {}
        self._transfers: dict[str, TransferRecord] = {}
        self._transfers_by_consumer: dict[tuple[str, str], str] = {}
        self._agreements: dict[tuple[str, str], str] = {}
        self._data_credentials: dict[str, str] = {}
        self._records_by_party: dict[str, int] = {}
        # Registered worker lifetimes: their process id, and a pidfd of that process where one is open.
        self._workers: dict[str, tuple[int, int | None]] = {}
        # The provider the first registration bound the state to; no other may register.
        self._provider: str | None = None

    def _alive(self, worker: str) -> bool:
        """Return whether ``worker`` is registered and its process has not exited, under the lock.

        With a pidfd the answer is exact, zombies and pid reuse included;
        without one, ``os.kill(pid, 0)`` answers, which takes a zombie for
        alive and a reused pid for the old process. A worker found dead is
        forgotten at once, so that a reused pid never brings it back.
        """
        entry = self._workers.get(worker)
        if entry is None:
            return False
        pid, pidfd = entry
        if pidfd is not None:
            poller = select.poll()
            poller.register(pidfd, select.POLLIN)
            alive = not poller.poll(0)
        else:
            alive = _process_exists(pid)
        if not alive:
            self._forget(worker)
        return alive

    def _require_live(self, token: str) -> None:
        """Refuse an operation creating ownership for the worker ``token`` names unless it is alive, under the lock."""
        if not self._alive(_worker_of(token)):
            raise ValueError("worker is not registered")

    def _forget(self, worker: str) -> None:
        """Forget a worker lifetime, closing its pidfd, under the lock."""
        entry = self._workers.pop(worker, None)
        if entry is not None and entry[1] is not None:
            os.close(entry[1])

    def register(self, worker: str, pid: int, *, provider: str) -> None:
        """Register a worker lifetime of ``provider`` running in process ``pid``."""
        if not isinstance(worker, str) or not worker or ":" in worker:
            raise ValueError("worker must be a non-empty string without ':'")
        if not isinstance(pid, int) or isinstance(pid, bool) or not 0 < pid < 2**31:
            raise ValueError("pid must be a positive process id")
        if not isinstance(provider, str) or not provider:
            raise ValueError("provider must be a non-empty string")
        with self._lock:
            if self._provider is not None and self._provider != provider:
                raise _ProviderMismatch(f"the DSP state already holds the processes of provider {self._provider!r}")
            entry = self._workers.get(worker) if self._alive(worker) else None
            if entry is not None:
                if entry[0] != pid:
                    raise ValueError("worker is registered for another process")
                return
            pidfd: int | None = None
            # A worker of this very process is alive while the process runs: only retirement ends it.
            pidfd_open = getattr(os, "pidfd_open", None) if pid != os.getpid() else None
            if pidfd_open is not None:
                try:
                    pidfd = pidfd_open(pid)
                except ProcessLookupError as error:
                    raise ValueError("the worker's process has exited") from error
                except OSError:
                    pidfd = None  # no pidfd here after all: os.kill answers instead
            if pidfd is None and not _process_exists(pid):
                raise ValueError("the worker's process has exited")
            self._workers[worker] = (pid, pidfd)
            self._provider = provider

    def retire(self, worker: str) -> None:
        """End a worker lifetime."""
        with self._lock:
            self._forget(worker)

    def _check_room(self, consumer: str, processes_per_party: int | None, processes: int | None) -> None:
        """Raise :class:`ProcessLimitReached` unless one more record of ``consumer`` fits, under the lock."""
        if processes is not None and len(self._negotiations) + len(self._transfers) >= processes:
            raise ProcessLimitReached("the provider holds its limit of processes")
        if processes_per_party is not None and self._records_by_party.get(consumer, 0) >= processes_per_party:
            raise ProcessLimitReached("the party holds its limit of processes")

    def _count(self, consumer: str, delta: int) -> None:
        """Adjust the number of records ``consumer`` holds, dropping the entry at zero, under the lock."""
        count = self._records_by_party.get(consumer, 0) + delta
        if count:
            self._records_by_party[consumer] = count
        else:
            self._records_by_party.pop(consumer, None)

    def create_negotiation(
        self,
        record: NegotiationRecord,
        *,
        processes_per_party: int | None,
        processes: int | None,
        claim: str | None = None,
    ) -> NegotiationRecord:
        """Store a new negotiation process."""
        with self._lock:
            if claim is not None:
                self._require_live(claim)
            if record.provider_pid in self._negotiations:
                raise ValueError("negotiation providerPid already exists")
            self._check_room(record.consumer, processes_per_party, processes)
            kept = claim if record.claim is None else record.claim
            record = replace(record, claim=_claim_after(record.state, _NEGOTIATION_TERMINAL, kept))
            self._negotiations[record.provider_pid] = record
            self._count(record.consumer, 1)
            return record

    def get_or_create_transfer_for_consumer(
        self,
        record: TransferRecord,
        *,
        processes_per_party: int | None,
        processes: int | None,
        claim: str | None = None,
    ) -> tuple[TransferRecord, bool]:
        """Recover a party's transfer for the candidate's consumer process ID, or store the candidate."""
        with self._lock:
            if claim is not None:
                self._require_live(claim)
            key = (record.consumer, record.consumer_pid)
            existing = self._transfers_by_consumer.get(key)
            if existing is not None:
                return self._transfers[existing], False
            self._check_room(record.consumer, processes_per_party, processes)
            if record.provider_pid in self._transfers:
                raise ValueError("transfer providerPid already exists")
            kept = claim if record.claim is None else record.claim
            record = replace(record, claim=_claim_after(record.state, _TRANSFER_TERMINAL, kept))
            self._transfers[record.provider_pid] = record
            self._transfers_by_consumer[key] = record.provider_pid
            self._count(record.consumer, 1)
            return record, True

    def transfer_for_consumer(self, consumer: str, consumer_pid: str) -> TransferRecord | None:
        """Return a party's transfer identified by its consumer process ID."""
        with self._lock:
            provider_pid = self._transfers_by_consumer.get((consumer, consumer_pid))
            return None if provider_pid is None else self._transfers[provider_pid]

    def negotiation(self, provider_pid: str) -> NegotiationRecord:
        """Return one negotiation snapshot."""
        with self._lock:
            return self._negotiations[provider_pid]

    def transfer(self, provider_pid: str) -> TransferRecord:
        """Return one transfer snapshot."""
        with self._lock:
            return self._transfers[provider_pid]

    def agreement(self, consumer: str, agreement_id: str) -> tuple[AgreementRecord, bool] | None:
        """Return a party's acknowledged agreement and whether it is valid."""
        with self._lock:
            provider_pid = self._agreements.get((consumer, agreement_id))
            if provider_pid is None:
                return None
            record = self._negotiations[provider_pid]
            if record.agreement is None or record.agreement.id != agreement_id:
                return None
            return record.agreement, _valid(record)

    def expired(self, now: datetime) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Return the open processes whose consumer can no longer authenticate."""
        with self._lock:
            return (
                tuple(pid for pid, record in self._negotiations.items() if _due(record, _NEGOTIATION_TERMINAL, now)),
                tuple(pid for pid, record in self._transfers.items() if _due(record, _TRANSFER_TERMINAL, now)),
            )

    def reserve_expired(
        self, now: datetime, *, token_prefix: str, limit: int, per_party_limit: int, pending: Mapping[str, int]
    ) -> tuple[tuple[tuple[NegotiationRecord, str], ...], tuple[tuple[TransferRecord, str], ...]]:
        """Reserve the termination of expired consumers' open processes, within the given limits."""
        with self._lock:
            self._require_live(token_prefix)
            taken: dict[str, int] = {}
            count = 0

            def admitted(record: NegotiationRecord | TransferRecord, terminal: frozenset[str]) -> bool:
                nonlocal count
                party = record.consumer
                if not _due(record, terminal, now) or pending.get(party, 0) + taken.get(party, 0) >= per_party_limit:
                    return False
                taken[party] = taken.get(party, 0) + 1
                count += 1
                return True

            transfers: list[tuple[TransferRecord, str]] = []
            negotiations: list[tuple[NegotiationRecord, str]] = []
            for pid, transfer in self._transfers.items():
                if count >= limit:
                    break
                if admitted(transfer, _TRANSFER_TERMINAL):
                    token = f"{token_prefix}{count}:expiry"
                    self._transfers[pid] = replace(transfer, pending_transition=token)
                    transfers.append((transfer, token))
            for pid, record in self._negotiations.items():
                if count >= limit:
                    break
                if admitted(record, _NEGOTIATION_TERMINAL):
                    token = f"{token_prefix}{count}:expiry"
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

    def _busy(self, kind: ProcessKind, provider_pid: str) -> bool:
        """Return whether a process has a reservation, a claim or a void due, under the lock."""
        if kind == "negotiation":
            negotiation = self._negotiations[provider_pid]
            return negotiation.pending_transition is not None or negotiation.claim is not None or negotiation.void_due
        transfer = self._transfers[provider_pid]
        return transfer.pending_transition is not None or transfer.claim is not None

    def evict(self, record: NegotiationRecord | TransferRecord) -> bool:
        """Remove a process and every index entry pointing at it."""
        kind: ProcessKind = "negotiation" if isinstance(record, NegotiationRecord) else "transfer"
        with self._lock:
            return self._evict(kind, record.provider_pid)

    def evict_expired(
        self, cutoff: datetime, *, keep: frozenset[tuple[ProcessKind, str]] = frozenset()
    ) -> tuple[int, frozenset[tuple[ProcessKind, str]]]:
        """Remove every process of a consumer that expired at or before ``cutoff``, except those in ``keep``."""

        def gone(record: NegotiationRecord | TransferRecord) -> bool:
            return record.consumer_expires_at is not None and record.consumer_expires_at <= cutoff

        with self._lock:
            found: list[tuple[ProcessKind, str]] = [
                ("negotiation", pid) for pid, record in self._negotiations.items() if gone(record)
            ]
            found.extend(("transfer", pid) for pid, record in self._transfers.items() if gone(record))
            kept = frozenset(key for key in found if key in keep)
            removed = sum(self._evict(*key) for key in found if key not in kept and not self._busy(*key))
            return removed, kept

    def evict_retained(
        self,
        now: datetime,
        *,
        terminal_retention: timedelta,
        agreement_retention: timedelta,
        keep: frozenset[tuple[ProcessKind, str]] = frozenset(),
    ) -> int:
        """Remove the terminal processes that their retention no longer keeps, except those in ``keep``."""

        def aged(record: NegotiationRecord | TransferRecord, retention: timedelta) -> bool:
            return record.terminal_at is not None and record.terminal_at + retention <= now

        with self._lock:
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
                if self._busy("negotiation", pid) or ("negotiation", pid) in keep:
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
                and not self._busy("transfer", pid)
                and ("transfer", pid) not in keep
                and aged(transfer, terminal_retention)
            ]
            removed = sum(self._evict("negotiation", pid) for pid in negotiations)
            return removed + sum(self._evict("transfer", pid) for pid in transfers)

    def reserve_negotiation(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        transition: str,
        token: str,
        claim: str | None = None,
        durable: bool = False,
    ) -> tuple[NegotiationRecord, str]:
        """Reserve an outbound negotiation transition under the caller's token."""
        with self._lock:
            self._require_live(token)
            record = self._negotiations[provider_pid]
            assert_transition(record, expected_states, allow_out_of_sync=transition == "termination")
            _check_claim(record, claim)
            reserved = replace(record, pending_transition=token)
            if transition == "finalized":
                reserved = replace(
                    reserved,
                    finalization_attempted=True,
                    agreement_durable=record.agreement_durable or (durable and record.consumer_expires_at is None),
                )
            self._negotiations[provider_pid] = reserved
            return record, token

    def reserve_transfer(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        transition: str,
        token: str,
        data_credential_sha256: str | None = None,
        claim: str | None = None,
    ) -> tuple[TransferRecord, str]:
        """Reserve an outbound transfer transition under the caller's token."""
        with self._lock:
            self._require_live(token)
            record = self._transfers[provider_pid]
            assert_transition(record, expected_states, allow_out_of_sync=transition == "termination")
            _check_claim(record, claim)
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

    def data_credential_transfer(self, data_credential_sha256: str) -> tuple[TransferRecord, bool] | None:
        """Return the transfer one of whose data credentials has this digest."""
        with self._lock:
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

    def release_transfer(
        self, provider_pid: str, token: str, *, claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED
    ) -> bool:
        """End an outbound transfer reservation that changes nothing."""
        with self._lock:
            record = self._transfers.get(provider_pid)
            if record is None or record.pending_transition != token:
                return False
            record = self._settle_credential(record, token, acknowledged=False)
            if claim is not ClaimUnchanged.UNCHANGED:
                record = replace(record, claim=_claim_after(record.state, _TRANSFER_TERMINAL, claim))
            self._transfers[provider_pid] = replace(record, pending_transition=None)
            return True

    def release_negotiation(
        self, provider_pid: str, token: str, *, claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED
    ) -> bool:
        """End an outbound negotiation reservation that changes nothing."""
        with self._lock:
            record = self._negotiations.get(provider_pid)
            if record is None or record.pending_transition != token:
                return False
            if claim is not ClaimUnchanged.UNCHANGED:
                record = replace(record, claim=_claim_after(record.state, _NEGOTIATION_TERMINAL, claim))
            self._negotiations[provider_pid] = replace(record, pending_transition=None)
            return True

    def commit_negotiation(
        self, provider_pid: str, token: str, *, state: str, agreement: AgreementRecord | None, now: datetime | None
    ) -> bool:
        """Commit an acknowledged negotiation callback when its token still matches."""
        with self._lock:
            record = self._negotiations.get(provider_pid)
            if record is None or record.pending_transition != token:
                return False
            self._negotiations[provider_pid] = replace(
                record,
                state=state,
                agreement=agreement if agreement is not None else record.agreement,
                pending_transition=None,
                claim=None,
                delivery=DeliveryStatus(),
                terminal_at=_terminal_at(record, state, _NEGOTIATION_TERMINAL, now),
                void_due=_void_due(record, state),
            )
            if agreement is not None:
                self._agreements[(record.consumer, agreement.id)] = provider_pid
            return True

    def commit_transfer(self, provider_pid: str, token: str, *, state: str, now: datetime | None) -> bool:
        """Commit an acknowledged transfer callback when its token still matches."""
        with self._lock:
            record = self._transfers.get(provider_pid)
            if record is None or record.pending_transition != token:
                return False
            terminal_at = _terminal_at(record, state, _TRANSFER_TERMINAL, now)
            record = self._settle_credential(record, token, acknowledged=True)
            self._transfers[provider_pid] = replace(
                record,
                state=state,
                pending_transition=None,
                claim=None,
                delivery=DeliveryStatus(),
                terminal_at=terminal_at,
            )
            return True

    def fail_negotiation(
        self,
        provider_pid: str,
        token: str,
        *,
        detail: str,
        retries: int,
        state: str | None,
        now: datetime | None,
        claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED,
    ) -> bool:
        """Record an unacknowledged negotiation callback failure."""
        with self._lock:
            record = self._negotiations.get(provider_pid)
            if record is None or record.pending_transition != token:
                return False
            new_state = record.state if state is None else state
            kept = record.claim if claim is ClaimUnchanged.UNCHANGED else claim
            self._negotiations[provider_pid] = replace(
                record,
                state=new_state,
                pending_transition=None,
                claim=_claim_after(new_state, _NEGOTIATION_TERMINAL, kept),
                delivery=DeliveryStatus(last_error=detail, retry_count=retries, out_of_sync=True),
                terminal_at=_terminal_at(record, new_state, _NEGOTIATION_TERMINAL, now),
                void_due=_void_due(record, new_state),
            )
            return True

    def fail_transfer(
        self,
        provider_pid: str,
        token: str,
        *,
        detail: str,
        retries: int,
        state: str | None,
        now: datetime | None,
        claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED,
    ) -> bool:
        """Record an unacknowledged transfer callback failure."""
        with self._lock:
            record = self._transfers.get(provider_pid)
            if record is None or record.pending_transition != token:
                return False
            new_state = record.state if state is None else state
            terminal_at = _terminal_at(record, new_state, _TRANSFER_TERMINAL, now)
            kept = record.claim if claim is ClaimUnchanged.UNCHANGED else claim
            record = self._settle_credential(record, token, acknowledged=False)
            self._transfers[provider_pid] = replace(
                record,
                state=new_state,
                pending_transition=None,
                claim=_claim_after(new_state, _TRANSFER_TERMINAL, kept),
                delivery=DeliveryStatus(last_error=detail, retry_count=retries, out_of_sync=True),
                terminal_at=terminal_at,
            )
            return True

    def receive_negotiation(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        state: str,
        now: datetime | None,
        claim: str | None = None,
    ) -> NegotiationRecord:
        """Commit an inbound negotiation transition atomically."""
        with self._lock:
            if claim is not None:
                self._require_live(claim)
            record = self._negotiations[provider_pid]
            assert_transition(record, expected_states, allow_out_of_sync=state == "TERMINATED")
            updated = replace(
                record,
                state=state,
                claim=_claim_after(state, _NEGOTIATION_TERMINAL, claim if record.claim is None else record.claim),
                delivery=DeliveryStatus() if state == "TERMINATED" else record.delivery,
                terminal_at=_terminal_at(record, state, _NEGOTIATION_TERMINAL, now),
                void_due=_void_due(record, state),
            )
            self._negotiations[provider_pid] = updated
            return updated

    def receive_transfer(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        state: str,
        now: datetime | None,
        claim: str | None = None,
    ) -> TransferRecord:
        """Commit an inbound transfer transition atomically."""
        with self._lock:
            if claim is not None:
                self._require_live(claim)
            record = self._transfers[provider_pid]
            assert_transition(record, expected_states, allow_out_of_sync=state == "TERMINATED")
            updated = replace(
                record,
                state=state,
                claim=_claim_after(state, _TRANSFER_TERMINAL, claim if record.claim is None else record.claim),
                delivery=DeliveryStatus() if state == "TERMINATED" else record.delivery,
                terminal_at=_terminal_at(record, state, _TRANSFER_TERMINAL, now),
            )
            self._transfers[provider_pid] = updated
            return updated

    def claim_transfer_replay(self, provider_pid: str, *, start_claim: str, repeat_claim: str) -> str | None:
        """Claim the start a repeated transfer request is owed, if it is owed one."""
        with self._lock:
            self._require_live(start_claim)
            self._require_live(repeat_claim)
            record = self._transfers.get(provider_pid)
            if (
                record is None
                or record.delivery.out_of_sync
                or record.pending_transition is not None
                or record.claim is not None
            ):
                return None
            claim = {"REQUESTED": start_claim, "STARTED": repeat_claim}.get(record.state)
            if claim is not None:
                self._transfers[provider_pid] = replace(record, claim=claim)
            return claim

    def disown(self, kind: ProcessKind, provider_pid: str, claim: str) -> bool:
        """Clear a process's claim if it is still ``claim``."""
        with self._lock:
            if kind == "negotiation":
                negotiation = self._negotiations.get(provider_pid)
                if negotiation is None or negotiation.claim != claim:
                    return False
                self._negotiations[provider_pid] = replace(negotiation, claim=None)
                return True
            transfer = self._transfers.get(provider_pid)
            if transfer is None or transfer.claim != claim:
                return False
            self._transfers[provider_pid] = replace(transfer, claim=None)
            return True

    def voids_due(self) -> tuple[NegotiationRecord, ...]:
        """Return the negotiations whose stored agreement's void is due."""
        with self._lock:
            return tuple(record for record in self._negotiations.values() if record.void_due)

    def void_done(self, provider_pid: str) -> bool:
        """Record that the void of a negotiation's stored agreement is written."""
        with self._lock:
            record = self._negotiations.get(provider_pid)
            if record is None or not record.void_due:
                return False
            self._negotiations[provider_pid] = replace(record, void_due=False)
            return True

    def recover(
        self,
        worker: str,
        *,
        held_tokens: frozenset[str],
        held_claims: frozenset[str],
        claim_prefix: str,
        limit: int,
        per_party_limit: int,
        pending: Mapping[str, int],
    ) -> tuple[NegotiationRecord | TransferRecord, ...]:
        """Settle the orphaned reservations and claims, handing the automatic steps still owed to ``worker``."""
        with self._lock:
            self._require_live(worker)
            bound = _counter_of(claim_prefix)
            if _worker_of(claim_prefix) != worker or bound is None:
                raise ValueError("claim_prefix must start with the recovering worker and a counter")
            alive: dict[str, bool] = {}

            def orphaned(token: str, held: frozenset[str]) -> bool:
                owner = _worker_of(token)
                if owner == worker:
                    # Its own tokens minted after the held sets were read are not known to them.
                    counter = _counter_of(token)
                    return token not in held and (counter is None or counter < bound)
                if owner not in alive:
                    alive[owner] = self._alive(owner)
                return not alive[owner]

            taken: dict[str, int] = {}
            recovered: list[NegotiationRecord | TransferRecord] = []

            def recover_one[R: (NegotiationRecord, TransferRecord)](record: R, terminal: frozenset[str]) -> R:
                token, claim = record.pending_transition, record.claim
                reserved = token is not None and orphaned(token, held_tokens)
                claimed = claim is not None and orphaned(claim, held_claims)
                if not reserved and (not claimed or token is not None):
                    return record  # nothing orphaned, or a live reservation to settle first
                purpose = _action_of(token) if token is not None and reserved else None
                action: str | None = None  # by default a reservation's own claim ends with it
                if purpose is not None and purpose not in _RELEASED_PURPOSES and purpose != "termination":
                    action = "termination"
                elif claim is not None and claimed and _action_of(claim) != purpose:
                    action = _action_of(claim)
                if record.state in terminal:
                    action = None
                party = record.consumer
                if action is not None and (
                    len(recovered) >= limit or pending.get(party, 0) + taken.get(party, 0) >= per_party_limit
                ):
                    return record  # left for a later call
                if token is not None and reserved:
                    if isinstance(record, TransferRecord):
                        record = self._settle_credential(record, token, acknowledged=False)
                    record = replace(record, pending_transition=None)
                    if purpose not in _RELEASED_PURPOSES:
                        lost = DeliveryStatus(last_error=_LOST_DETAIL, retry_count=0, out_of_sync=True)
                        record = replace(record, delivery=lost)
                if action is not None:
                    record = replace(record, claim=f"{claim_prefix}{len(recovered) + 1}:{action}")
                    recovered.append(record)
                    taken[party] = taken.get(party, 0) + 1
                elif claimed:
                    record = replace(record, claim=None)
                return record

            for pid, transfer in self._transfers.items():
                self._transfers[pid] = recover_one(transfer, _TRANSFER_TERMINAL)
            for pid, negotiation in self._negotiations.items():
                self._negotiations[pid] = recover_one(negotiation, _NEGOTIATION_TERMINAL)
            for name in list(self._workers):
                self._alive(name)  # forgets the dead
            return tuple(recovered)


def _process_exists(pid: int) -> bool:
    """Return whether a process ``pid`` exists, by ``os.kill(pid, 0)``: a zombie exists, and so does a reused pid."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _due(record: NegotiationRecord | TransferRecord, terminal: frozenset[str], now: datetime) -> bool:
    """Return whether an open process with no callback in flight has a consumer expired at or before ``now``."""
    return (
        record.consumer_expires_at is not None
        and record.consumer_expires_at <= now
        and record.state not in terminal
        and record.pending_transition is None
    )


class DspStateHandler(ABC):
    """Hold the DSP negotiation and transfer processes, one atomic step per call.

    Every process state a provider keeps between requests sits behind this
    interface, so that the mechanism holding it can be swapped. Each method is
    one atomic step. Its arguments and results are picklable values: plain
    values (``str``, ``int``, ``bool``, ``None``), records, UTC datetimes,
    timedeltas, and tuples, frozensets and mappings of these; no callable
    crosses the interface, and no lock or transaction is visible
    outside it. A handler reads no clock: callers pass ``now``. A method
    raises only :class:`KeyError`, :class:`ValueError`,
    :class:`TransitionRejected` and :class:`ProcessLimitReached`, except
    :meth:`open` and :meth:`close`. A transition is checked with
    ``assert_transition``, whose refusal of a process with a pending
    callback the provider tells apart, by type, from other refusals.

    Callback transitions are reserved under a unique pending token the caller
    mints, sent by the provider in between calls, then committed only when
    the reservation still belongs to that callback. A caller that loses track
    of a reservation call (it was cancelled, say) can still settle it by its
    token: settling a reservation that never happened changes nothing.

    A process's ``claim`` names the one provider worker that owes its next
    automatic step, so that workers sharing a handler never schedule one step
    twice. Claims are caller-minted tokens compared by identity only. The
    creating and receiving operations, and :meth:`claim_transfer_replay`, set
    one only on a process that holds none; an automatic step reserves with
    its claim and is refused once the process holds another or none, while
    manual operations reserve without one. A commit, and any entry to a
    terminal state, clears the claim; a failure or release sets the one its
    caller passes, by default keeping it; :meth:`disown` clears it
    conditionally.

    Every token names the provider worker lifetime that minted it, by its
    text before the first ``:``, and its action or purpose, by its text after
    the last ``:``. A worker registers (:meth:`register`) before it creates
    any ownership, and an operation that would create a reservation or a
    claim for a worker that is not alive (never registered, retired, or whose
    process has exited) raises :class:`ValueError` and changes nothing.
    Settling what exists stays open to anyone: a failure or release passing
    a ``claim``, like a record already carrying a claim or reservation, may
    leave a process holding the claim of a dead worker, which recovery then
    treats as orphaned. What dead workers leave behind, any live worker
    settles through :meth:`recover`.

    A process entering a terminal state (``FINALIZED`` or ``TERMINATED`` for a
    negotiation, ``COMPLETED`` or ``TERMINATED`` for a transfer) records the
    ``now`` its settlement is given as its ``terminal_at``. Records stay until
    :meth:`evict_expired` or :meth:`evict_retained` removes them, together
    with every index entry pointing at them.

    A negotiation's agreement is valid once a ``finalized`` reservation was
    made (``finalization_attempted``) and until the negotiation is
    terminated. One reserved with ``durable`` by a provider storing
    agreements, for a party that never expires, may have been stored: its
    entry to ``TERMINATED``, by any path, sets ``void_due`` until
    :meth:`void_done`, and neither eviction removes it meanwhile.
    """

    async def open(self) -> None:
        """Prepare the handler for use, before any other call; the application lifespan calls it.

        Opening an open handler does nothing. This default does nothing.
        """

    async def close(self) -> None:
        """Release what :meth:`open` acquired; the application lifespan calls it at shutdown.

        Closing a closed handler does nothing. This default does nothing.
        """

    @abstractmethod
    async def create_negotiation(
        self,
        record: NegotiationRecord,
        *,
        processes_per_party: int | None,
        processes: int | None,
        claim: str | None = None,
    ) -> NegotiationRecord:
        """Store a new negotiation process.

        :param record: Initial negotiation record to store.
        :param processes_per_party: Most records (negotiations and transfers,
            in any state) one party may hold, or ``None`` for no bound.
        :param processes: Most records in total, or ``None`` for no bound.
        :param claim: Claim token of the caller's automatic step that is to
            follow, set as the process's claim only if it holds none.
        :return: Stored immutable snapshot.
        :raises ValueError: If its provider process identifier already exists,
            or ``claim`` names a worker that is not alive.
        :raises ProcessLimitReached: If the party, or the handler, already
            holds its limit of records.
        """

    @abstractmethod
    async def get_or_create_transfer_for_consumer(
        self,
        record: TransferRecord,
        *,
        processes_per_party: int | None,
        processes: int | None,
        claim: str | None = None,
    ) -> tuple[TransferRecord, bool]:
        """Atomically recover or store one transfer for a party's consumer process ID.

        This is the only way a transfer is stored. Recovery is scoped to the
        party: two parties using the same consumer process identifier never see
        each other's transfer. When the party already has a transfer for the
        candidate's consumer process identifier, that one is returned and the
        candidate, with its provider process identifier, is left unused.

        :param record: Candidate new transfer, naming its party and consumer
            process identifier.
        :param processes_per_party: Most records (negotiations and transfers,
            in any state) one party may hold, or ``None`` for no bound.
        :param processes: Most records in total, or ``None`` for no bound.
        :param claim: Claim token of the caller's automatic start, set as the
            claim of a stored candidate that holds none; an existing record is
            returned unchanged.
        :return: ``(record, True)`` when stored, otherwise the existing record
            and ``False``.
        :raises ValueError: If the candidate's provider process identifier
            already exists, or ``claim`` names a worker that is not alive.
        :raises ProcessLimitReached: If a new record is needed and the party, or
            the handler, already holds its limit of records; an existing
            record is recovered whatever the limits.
        """

    @abstractmethod
    async def transfer_for_consumer(self, consumer: str, consumer_pid: str) -> TransferRecord | None:
        """Return a party's transfer identified by its consumer process ID.

        :param consumer: Authenticated party identifier owning the transfer.
        :param consumer_pid: Consumer transfer-process identifier.
        :return: Current immutable snapshot, or ``None`` when the party has none.
        """

    @abstractmethod
    async def negotiation(self, provider_pid: str) -> NegotiationRecord:
        """Return one negotiation snapshot.

        :param provider_pid: Provider process identifier to resolve.
        :return: Immutable negotiation snapshot.
        :raises KeyError: If no such process exists.
        """

    @abstractmethod
    async def transfer(self, provider_pid: str) -> TransferRecord:
        """Return one transfer snapshot.

        :param provider_pid: Provider transfer-process identifier to resolve.
        :return: Immutable transfer snapshot.
        :raises KeyError: If no such process exists.
        """

    @abstractmethod
    async def agreement(self, consumer: str, agreement_id: str) -> tuple[AgreementRecord, bool] | None:
        """Return a party's acknowledged agreement and whether it is valid.

        Agreements are indexed by the party that negotiated them, so another
        party's agreement is indistinguishable from an unknown one. An
        agreement is valid when its negotiation is ``FINALIZED``, or
        ``VERIFIED`` with its finalization attempted.

        :param consumer: Authenticated party identifier the agreement was made with.
        :param agreement_id: Agreement identifier to resolve.
        :return: Agreement record paired with whether it is valid, or ``None``
            when the party has no such agreement.
        """

    @abstractmethod
    async def reserve_expired(
        self, now: datetime, *, token_prefix: str, limit: int, per_party_limit: int, pending: Mapping[str, int]
    ) -> tuple[tuple[tuple[NegotiationRecord, str], ...], tuple[tuple[TransferRecord, str], ...]]:
        """Reserve the termination of the open processes whose consumer can no longer authenticate.

        A process is open when its state is not terminal; one with a callback
        in flight is left out until that callback settles. Of the open
        processes whose consumer expired at or before ``now``, transfers
        first, each is reserved in one step while fewer than ``limit`` are reserved by the
        call and its party's ``pending`` count plus those reserved for it by
        the call stays below ``per_party_limit``; the others are left as they
        are. Each reservation carries the token ``token_prefix`` followed by
        its 1-based index in the call and ``:expiry``, so that the process can
        make no other transition until the reservation settles.

        :param now: Aware current time; a consumer expiring at or before it has expired.
        :param token_prefix: Caller-minted prefix of the reservation tokens.
        :param limit: Most processes the call reserves.
        :param per_party_limit: Bound on one party's ``pending`` count plus
            the processes the call reserves for it.
        :param pending: Count, per party, that the call's reservations add to;
            a party missing from it counts zero.
        :return: Pre-reservation snapshots and tokens of such negotiations, then of such transfers.
        :raises ValueError: If ``token_prefix`` names a worker that is not alive.
        """

    @abstractmethod
    async def evict_expired(
        self, cutoff: datetime, *, keep: frozenset[tuple[ProcessKind, str]] = frozenset()
    ) -> tuple[int, frozenset[tuple[ProcessKind, str]]]:
        """Remove every process, in any state, whose consumer expired at or before ``cutoff``.

        Finding and removing the processes is one step. A process in ``keep``
        is kept and returned instead, so that the caller can settle what keeps
        it busy and call again. A process with a reservation or a claim,
        whoever holds it, or with a void due, is never removed.

        A removed process goes with every index entry pointing at it: for a
        negotiation its agreement's entry; for a transfer its party's consumer
        process identifier entry (its idempotency key) and the digests of its
        current and pending data credentials. Afterwards the process, its
        agreement and its credentials are unknown, as if they had never existed.

        :param cutoff: Aware time.
        :param keep: ``(kind, providerPid)`` keys of the processes something
            outside the handler still uses.
        :return: Number of processes removed, and the ``(kind, providerPid)``
            keys of the processes kept because they are in ``keep``.
        """

    @abstractmethod
    async def evict_retained(
        self,
        now: datetime,
        *,
        terminal_retention: timedelta,
        agreement_retention: timedelta,
        keep: frozenset[tuple[ProcessKind, str]] = frozenset(),
    ) -> int:
        """Remove the terminal processes that their retention no longer keeps.

        Removed, in one step:

        - a ``TERMINATED`` negotiation, and a ``COMPLETED`` or ``TERMINATED``
          transfer, terminal for at least ``terminal_retention``;
        - a ``FINALIZED`` negotiation, with its agreement, once its consumer
          has expired (at or before ``now``), or, for a consumer that never
          expires, finalized for at least ``agreement_retention``.

        A process with a callback reservation, a claim or a void due, or in
        ``keep``, is never removed, nor a negotiation whose agreement a transfer that is not
        terminal still uses. A terminal process whose settlement had no time
        to record (``terminal_at`` is ``None``) gets ``now`` as its
        ``terminal_at`` instead, so its retention runs from then.

        A removed process goes with every index entry pointing at it: for a
        negotiation its agreement's entry; for a transfer its party's consumer
        process identifier entry (its idempotency key) and the digests of its
        current and pending data credentials. Afterwards the process, its
        agreement and its credentials are unknown, as if they had never existed.

        :param now: Aware current time.
        :param terminal_retention: How long terminated and completed processes are retained.
        :param agreement_retention: How long a finalized negotiation of a
            consumer that never expires is retained.
        :param keep: ``(kind, providerPid)`` keys of the processes something
            outside the handler still uses.
        :return: Number of processes removed.
        """

    @abstractmethod
    async def reserve_negotiation(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        transition: str,
        token: str,
        claim: str | None = None,
        durable: bool = False,
    ) -> tuple[NegotiationRecord, str]:
        """Reserve an outbound negotiation transition until it is settled.

        A ``finalized`` transition sets ``finalization_attempted``, and with
        ``durable``, for a party that never expires, ``agreement_durable``; a
        later settlement keeps both.

        :param provider_pid: Provider process identifier to transition.
        :param expected_states: States from which the transition is valid.
        :param transition: Descriptive local transition name; ``termination``
            is admitted out of sync, and ``finalized`` attempts the finalization.
        :param token: Caller-minted reservation token, unique to this reservation.
        :param claim: Claim token of the automatic step reserving, which the
            process must still hold; ``None`` for a manual operation.
        :param durable: Whether the provider stores agreements, so that a
            finalized agreement may be stored before it is announced.
        :return: Pre-transition snapshot and the reservation token.
        :raises KeyError: If no such process exists.
        :raises TransitionRejected: If another callback is pending, the state
            is invalid, or the process does not hold ``claim``.
        :raises ValueError: If ``token`` names a worker that is not alive.
        """

    @abstractmethod
    async def reserve_transfer(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        transition: str,
        token: str,
        data_credential_sha256: str | None = None,
        claim: str | None = None,
    ) -> tuple[TransferRecord, str]:
        """Reserve an outbound transfer transition until it is settled.

        This is the only place a data credential is recorded.

        :param provider_pid: Provider transfer-process identifier to transition.
        :param expected_states: States from which the transition is valid.
        :param transition: Descriptive local transition name; ``termination``
            is admitted out of sync.
        :param token: Caller-minted reservation token, unique to this reservation.
        :param data_credential_sha256: Digest of a data credential this
            transition carries, bound to this reservation as the pending
            credential. The transfer's previous credential keeps resolving
            until :meth:`commit_transfer` replaces it; :meth:`fail_transfer`
            and :meth:`release_transfer` drop the pending one instead.
        :param claim: Claim token of the automatic step reserving, which the
            process must still hold; ``None`` for a manual operation.
        :return: Pre-transition snapshot and the reservation token.
        :raises KeyError: If no such process exists.
        :raises TransitionRejected: If another callback is pending, the state
            is invalid, or the process does not hold ``claim``.
        :raises ValueError: If ``token`` names a worker that is not alive.
        """

    @abstractmethod
    async def data_credential_transfer(self, data_credential_sha256: str) -> tuple[TransferRecord, bool] | None:
        """Return the transfer one of whose data credentials has this digest.

        :param data_credential_sha256: SHA-256 hex digest of a presented credential.
        :return: Snapshot of that transfer, paired with whether the digest is
            that of the credential of a start still being delivered rather than
            the acknowledged one; ``None`` when no credential has it.
        """

    @abstractmethod
    async def release_transfer(
        self, provider_pid: str, token: str, *, claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED
    ) -> bool:
        """End an outbound transfer reservation that changes nothing, as if it was never made.

        For a callback that is not a transition (a repeated start): the state and
        delivery health are kept, and a pending data credential is dropped.

        :param provider_pid: Provider transfer-process identifier to update.
        :param token: Reservation token given to :meth:`reserve_transfer`.
        :param claim: Claim the process holds afterwards, unless it is
            terminal; :attr:`~httk.serve.dsp.state.ClaimUnchanged.UNCHANGED` keeps the current one.
        :return: Whether this reservation was still current and was released.
        """

    @abstractmethod
    async def release_negotiation(
        self, provider_pid: str, token: str, *, claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED
    ) -> bool:
        """End an outbound negotiation reservation that changes nothing, as if it was never made.

        For a callback that was never attempted: the state and delivery health are kept.

        :param provider_pid: Provider process identifier to update.
        :param token: Reservation token given to :meth:`reserve_negotiation`.
        :param claim: Claim the process holds afterwards, unless it is
            terminal; :attr:`~httk.serve.dsp.state.ClaimUnchanged.UNCHANGED` keeps the current one.
        :return: Whether this reservation was still current and was released.
        """

    @abstractmethod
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

        The process's claim is cleared.

        :param provider_pid: Provider process identifier to update.
        :param token: Reservation token given to :meth:`reserve_negotiation`.
        :param state: Newly acknowledged DSP state.
        :param agreement: Agreement to store, if an agreement was acknowledged.
        :param now: Aware time of the settlement, recorded as ``terminal_at``
            when the process enters a terminal state; ``None`` leaves it unset.
        :return: Whether this reservation was still current and was committed.
        """

    @abstractmethod
    async def commit_transfer(self, provider_pid: str, token: str, *, state: str, now: datetime | None = None) -> bool:
        """Commit an acknowledged transfer callback when its token still matches.

        A data credential the callback carried replaces the transfer's previous
        one, and the process's claim is cleared.

        :param provider_pid: Provider transfer-process identifier to update.
        :param token: Reservation token given to :meth:`reserve_transfer`.
        :param state: Newly acknowledged DSP state.
        :param now: Aware time of the settlement, recorded as ``terminal_at``
            when the process enters a terminal state; ``None`` leaves it unset.
        :return: Whether this reservation was still current and was committed.
        """

    @abstractmethod
    async def fail_negotiation(
        self,
        provider_pid: str,
        token: str,
        *,
        detail: str,
        retries: int,
        state: str | None = None,
        now: datetime | None = None,
        claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED,
    ) -> bool:
        """Record an unacknowledged negotiation callback failure.

        :param provider_pid: Provider process identifier to update.
        :param token: Reservation token given to :meth:`reserve_negotiation`.
        :param detail: Safe callback failure detail.
        :param retries: Delivery attempts used for the failed callback.
        :param state: State to enter regardless, for a transition the provider
            makes without the peer's acknowledgement; by default the state is kept.
        :param now: Aware time of the settlement, recorded as ``terminal_at``
            when the process enters a terminal state; ``None`` leaves it unset.
        :param claim: Claim the process holds afterwards, unless it is
            terminal; :attr:`~httk.serve.dsp.state.ClaimUnchanged.UNCHANGED` keeps the current one.
        :return: Whether this reservation was still current and was updated.
        """

    @abstractmethod
    async def fail_transfer(
        self,
        provider_pid: str,
        token: str,
        *,
        detail: str,
        retries: int,
        state: str | None = None,
        now: datetime | None = None,
        claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED,
    ) -> bool:
        """Record an unacknowledged transfer callback failure.

        A data credential the callback carried is dropped.

        :param provider_pid: Provider transfer-process identifier to update.
        :param token: Reservation token given to :meth:`reserve_transfer`.
        :param detail: Safe callback failure detail.
        :param retries: Delivery attempts used for the failed callback.
        :param state: State to enter regardless, for a transition the provider
            makes without the peer's acknowledgement; by default the state is kept.
        :param now: Aware time of the settlement, recorded as ``terminal_at``
            when the process enters a terminal state; ``None`` leaves it unset.
        :param claim: Claim the process holds afterwards, unless it is
            terminal; :attr:`~httk.serve.dsp.state.ClaimUnchanged.UNCHANGED` keeps the current one.
        :return: Whether this reservation was still current and was updated.
        """

    @abstractmethod
    async def receive_negotiation(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        state: str,
        now: datetime | None = None,
        claim: str | None = None,
    ) -> NegotiationRecord:
        """Commit an inbound negotiation transition atomically.

        :param provider_pid: Provider process identifier to update.
        :param expected_states: States from which the inbound transition is valid.
        :param state: Newly received DSP state; ``TERMINATED`` is admitted out of sync.
        :param now: Aware time of the settlement, recorded as ``terminal_at``
            when the process enters a terminal state; ``None`` leaves it unset.
        :param claim: Claim token of the caller's automatic step that is to
            follow, set as the process's claim only if it holds none.
            A terminal ``state`` clears the claim instead.
        :return: Updated immutable process snapshot.
        :raises KeyError: If no such process exists.
        :raises TransitionRejected: If another callback is pending or the state is invalid.
        :raises ValueError: If ``claim`` names a worker that is not alive.
        """

    @abstractmethod
    async def receive_transfer(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        state: str,
        now: datetime | None = None,
        claim: str | None = None,
    ) -> TransferRecord:
        """Commit an inbound transfer transition atomically.

        :param provider_pid: Provider transfer-process identifier to update.
        :param expected_states: States from which the inbound transition is valid.
        :param state: Newly received DSP state; ``TERMINATED`` is admitted out of sync.
        :param now: Aware time of the settlement, recorded as ``terminal_at``
            when the process enters a terminal state; ``None`` leaves it unset.
        :param claim: Claim token of the caller's automatic step that is to
            follow, set as the process's claim only if it holds none.
            A terminal ``state`` clears the claim instead.
        :return: Updated immutable process snapshot.
        :raises KeyError: If no such process exists.
        :raises TransitionRejected: If another callback is pending or the state is invalid.
        :raises ValueError: If ``claim`` names a worker that is not alive.
        """

    @abstractmethod
    async def claim_transfer_replay(self, provider_pid: str, *, start_claim: str, repeat_claim: str) -> str | None:
        """Claim the start a repeated transfer request is owed, if it is owed one.

        A transfer that is not out of sync and has neither a reservation nor a
        claim is owed its start when ``REQUESTED`` and a repeated start when
        ``STARTED``; it then takes the matching claim, in the same step.

        :param provider_pid: Provider transfer-process identifier.
        :param start_claim: Claim token for a start.
        :param repeat_claim: Claim token for a repeated start.
        :return: The claim set, or ``None`` when nothing is owed or no such
            transfer exists.
        :raises ValueError: If a claim names a worker that is not alive.
        """

    @abstractmethod
    async def disown(self, kind: ProcessKind, provider_pid: str, claim: str) -> bool:
        """Clear a process's claim if it is still ``claim``.

        An automatic step calls it once it is settled, so that a claim already
        handed over, or cleared, is left as it is.

        :param kind: Process kind.
        :param provider_pid: Provider process identifier.
        :param claim: Claim token to clear.
        :return: Whether the process held ``claim`` and it was cleared.
        """

    @abstractmethod
    async def voids_due(self) -> tuple[NegotiationRecord, ...]:
        """Return the negotiations whose stored agreement's void is due.

        :return: Snapshots of the negotiations with ``void_due`` set.
        """

    @abstractmethod
    async def void_done(self, provider_pid: str) -> bool:
        """Record that the void of a negotiation's stored agreement is written, clearing ``void_due``.

        :param provider_pid: Provider process identifier.
        :return: Whether the negotiation had a void due, now cleared.
        """

    @abstractmethod
    async def register(self, worker: str, pid: int, *, provider: str) -> None:
        """Register a worker lifetime, before it creates any ownership.

        Registering a registered worker again with the same process changes
        nothing. A worker is alive from its registration until it is retired
        or its process exits. Where :func:`os.pidfd_open` is available a
        handler watches the process through a pidfd opened here, which sees
        an exited process (a zombie too) exactly and is immune to pid reuse;
        elsewhere it asks ``os.kill(pid, 0)``, which takes a zombie, or a new
        process reusing the pid, for the worker's.

        The first registration binds the state to its ``provider``: the
        processes of one provider are never mixed with another's.

        :param worker: Worker identifier: the text before the first ``:`` of
            every claim and reservation token the lifetime mints. A fresh one
            for every lifetime.
        :param pid: Process the worker runs in.
        :param provider: Identity of the provider the worker serves, its
            ``service_id``.
        :raises ValueError: If ``worker`` is empty or contains ``:``, ``pid``
            is not a positive 32-bit process id, ``provider`` is empty, the
            state is bound to another provider, the worker is registered for
            another process, or the process has exited.
        """

    @abstractmethod
    async def retire(self, worker: str) -> None:
        """End a worker lifetime; its reservations and claims are orphaned from now on.

        Retiring a worker that is not registered changes nothing.

        :param worker: Worker identifier given to :meth:`register`.
        """

    @abstractmethod
    async def recover(
        self,
        worker: str,
        *,
        held_tokens: frozenset[str],
        held_claims: frozenset[str],
        claim_prefix: str,
        limit: int,
        per_party_limit: int,
        pending: Mapping[str, int],
    ) -> tuple[NegotiationRecord | TransferRecord, ...]:
        """Settle the orphaned reservations and claims, in one step, handing ``worker`` the automatic steps owed.

        A worker is dead when it is not registered (it was retired, or never
        registered) or its process has exited. Orphaned are the reservations
        and claims of dead workers, and those of ``worker`` itself minted
        before ``claim_prefix`` (by its counter) that are not in its held
        sets, which a cancelled call left behind. A claim of a process with a
        reservation that is not orphaned is left for a later call.

        An orphaned reservation is settled by its purpose, the text after the
        last ``:`` of its token: ``repeat-start`` and ``expiry`` are
        released, dropping a pending data credential; ``termination`` is
        failed, keeping the state and recording the process out of sync; any
        other is failed the same way, and the process's claim becomes a new
        ``termination`` claim of ``worker``, whose provider terminates it as
        after a failed callback. An orphaned claim then left on the process
        passes to ``worker`` as a new claim with the same action, except the
        claim of a released or failed reservation's own action, which ends
        with it. A process in a terminal state never gets a claim.

        Each new claim is ``claim_prefix`` followed by its 1-based index in the
        call, ``:`` and the action. A process that would get one is left as it
        is once ``limit`` processes got one in the call, or its party's
        ``pending`` count plus those it got in the call reaches
        ``per_party_limit``. Dead workers are then forgotten; a handler may
        forget one as soon as it finds it dead, since unknown and dead
        workers are alike.

        :param worker: Live worker recovering.
        :param held_tokens: Reservation tokens ``worker`` holds.
        :param held_claims: Claims ``worker`` holds.
        :param claim_prefix: ``worker:counter:`` and any text, the counter
            minted after the held sets were read.
        :param limit: Most processes the call hands to ``worker``.
        :param per_party_limit: Bound on one party's ``pending`` count plus
            the processes the call hands to ``worker`` for it.
        :param pending: Count, per party, that the call's new claims add to;
            a party missing from it counts zero.
        :return: Snapshots, after recovery, of the processes whose claims now
            belong to ``worker``.
        :raises ValueError: If ``worker`` is dead, or ``claim_prefix`` does not
            start with ``worker`` and a counter.
        """


class SingleProcessMemoryStateHandler(DspStateHandler):
    """Hold the DSP processes in the memory of this process.

    The handler serves one process. Its records live in a synchronous core
    guarded by one thread lock, so it is not bound to an event loop. Its state
    is lost with the process.
    """

    def __init__(self) -> None:
        self._core = _MemoryStateCore()

    async def create_negotiation(
        self,
        record: NegotiationRecord,
        *,
        processes_per_party: int | None,
        processes: int | None,
        claim: str | None = None,
    ) -> NegotiationRecord:
        """Store a new negotiation process."""
        return self._core.create_negotiation(
            record, processes_per_party=processes_per_party, processes=processes, claim=claim
        )

    async def get_or_create_transfer_for_consumer(
        self,
        record: TransferRecord,
        *,
        processes_per_party: int | None,
        processes: int | None,
        claim: str | None = None,
    ) -> tuple[TransferRecord, bool]:
        """Atomically recover or store one transfer for a party's consumer process ID."""
        return self._core.get_or_create_transfer_for_consumer(
            record, processes_per_party=processes_per_party, processes=processes, claim=claim
        )

    async def transfer_for_consumer(self, consumer: str, consumer_pid: str) -> TransferRecord | None:
        """Return a party's transfer identified by its consumer process ID."""
        return self._core.transfer_for_consumer(consumer, consumer_pid)

    async def negotiation(self, provider_pid: str) -> NegotiationRecord:
        """Return one negotiation snapshot."""
        return self._core.negotiation(provider_pid)

    async def transfer(self, provider_pid: str) -> TransferRecord:
        """Return one transfer snapshot."""
        return self._core.transfer(provider_pid)

    async def agreement(self, consumer: str, agreement_id: str) -> tuple[AgreementRecord, bool] | None:
        """Return a party's acknowledged agreement and whether it is valid."""
        return self._core.agreement(consumer, agreement_id)

    async def expired(self, now: datetime) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Return the open processes whose consumer can no longer authenticate.

        A process is open when its state is not terminal; one with a callback in
        flight is left out until that callback settles.

        :param now: Aware current time; a consumer expiring at or before it has expired.
        :return: Provider process identifiers of such negotiations, then of such transfers.
        """
        return self._core.expired(now)

    async def reserve_expired(
        self, now: datetime, *, token_prefix: str, limit: int, per_party_limit: int, pending: Mapping[str, int]
    ) -> tuple[tuple[tuple[NegotiationRecord, str], ...], tuple[tuple[TransferRecord, str], ...]]:
        """Reserve the termination of the open processes whose consumer can no longer authenticate."""
        return self._core.reserve_expired(
            now, token_prefix=token_prefix, limit=limit, per_party_limit=per_party_limit, pending=pending
        )

    async def evict(self, record: NegotiationRecord | TransferRecord) -> bool:
        """Remove a process and every index entry pointing at it, as the bulk evictions do.

        The process is looked up by its provider process identifier, so any
        snapshot of it will do.

        :param record: Snapshot of the negotiation or transfer to remove.
        :return: Whether the process existed and was removed.
        """
        return self._core.evict(record)

    async def evict_expired(
        self, cutoff: datetime, *, keep: frozenset[tuple[ProcessKind, str]] = frozenset()
    ) -> tuple[int, frozenset[tuple[ProcessKind, str]]]:
        """Remove every process, in any state, whose consumer expired at or before ``cutoff``."""
        return self._core.evict_expired(cutoff, keep=keep)

    async def evict_retained(
        self,
        now: datetime,
        *,
        terminal_retention: timedelta,
        agreement_retention: timedelta,
        keep: frozenset[tuple[ProcessKind, str]] = frozenset(),
    ) -> int:
        """Remove the terminal processes that their retention no longer keeps."""
        return self._core.evict_retained(
            now, terminal_retention=terminal_retention, agreement_retention=agreement_retention, keep=keep
        )

    async def reserve_negotiation(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        transition: str,
        token: str,
        claim: str | None = None,
        durable: bool = False,
    ) -> tuple[NegotiationRecord, str]:
        """Reserve an outbound negotiation transition until it is settled."""
        return self._core.reserve_negotiation(
            provider_pid,
            expected_states=expected_states,
            transition=transition,
            token=token,
            claim=claim,
            durable=durable,
        )

    async def reserve_transfer(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        transition: str,
        token: str,
        data_credential_sha256: str | None = None,
        claim: str | None = None,
    ) -> tuple[TransferRecord, str]:
        """Reserve an outbound transfer transition until it is settled."""
        return self._core.reserve_transfer(
            provider_pid,
            expected_states=expected_states,
            transition=transition,
            token=token,
            data_credential_sha256=data_credential_sha256,
            claim=claim,
        )

    async def data_credential_transfer(self, data_credential_sha256: str) -> tuple[TransferRecord, bool] | None:
        """Return the transfer one of whose data credentials has this digest."""
        return self._core.data_credential_transfer(data_credential_sha256)

    async def release_transfer(
        self, provider_pid: str, token: str, *, claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED
    ) -> bool:
        """End an outbound transfer reservation that changes nothing, as if it was never made."""
        return self._core.release_transfer(provider_pid, token, claim=claim)

    async def release_negotiation(
        self, provider_pid: str, token: str, *, claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED
    ) -> bool:
        """End an outbound negotiation reservation that changes nothing, as if it was never made."""
        return self._core.release_negotiation(provider_pid, token, claim=claim)

    async def commit_negotiation(
        self,
        provider_pid: str,
        token: str,
        *,
        state: str,
        agreement: AgreementRecord | None,
        now: datetime | None = None,
    ) -> bool:
        """Commit an acknowledged negotiation callback when its token still matches."""
        return self._core.commit_negotiation(provider_pid, token, state=state, agreement=agreement, now=now)

    async def commit_transfer(self, provider_pid: str, token: str, *, state: str, now: datetime | None = None) -> bool:
        """Commit an acknowledged transfer callback when its token still matches."""
        return self._core.commit_transfer(provider_pid, token, state=state, now=now)

    async def fail_negotiation(
        self,
        provider_pid: str,
        token: str,
        *,
        detail: str,
        retries: int,
        state: str | None = None,
        now: datetime | None = None,
        claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED,
    ) -> bool:
        """Record an unacknowledged negotiation callback failure."""
        return self._core.fail_negotiation(
            provider_pid, token, detail=detail, retries=retries, state=state, now=now, claim=claim
        )

    async def fail_transfer(
        self,
        provider_pid: str,
        token: str,
        *,
        detail: str,
        retries: int,
        state: str | None = None,
        now: datetime | None = None,
        claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED,
    ) -> bool:
        """Record an unacknowledged transfer callback failure."""
        return self._core.fail_transfer(
            provider_pid, token, detail=detail, retries=retries, state=state, now=now, claim=claim
        )

    async def receive_negotiation(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        state: str,
        now: datetime | None = None,
        claim: str | None = None,
    ) -> NegotiationRecord:
        """Commit an inbound negotiation transition atomically."""
        return self._core.receive_negotiation(
            provider_pid, expected_states=expected_states, state=state, now=now, claim=claim
        )

    async def receive_transfer(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        state: str,
        now: datetime | None = None,
        claim: str | None = None,
    ) -> TransferRecord:
        """Commit an inbound transfer transition atomically."""
        return self._core.receive_transfer(
            provider_pid, expected_states=expected_states, state=state, now=now, claim=claim
        )

    async def claim_transfer_replay(self, provider_pid: str, *, start_claim: str, repeat_claim: str) -> str | None:
        """Claim the start a repeated transfer request is owed, if it is owed one."""
        return self._core.claim_transfer_replay(provider_pid, start_claim=start_claim, repeat_claim=repeat_claim)

    async def disown(self, kind: ProcessKind, provider_pid: str, claim: str) -> bool:
        """Clear a process's claim if it is still ``claim``."""
        return self._core.disown(kind, provider_pid, claim)

    async def voids_due(self) -> tuple[NegotiationRecord, ...]:
        """Return the negotiations whose stored agreement's void is due."""
        return self._core.voids_due()

    async def void_done(self, provider_pid: str) -> bool:
        """Record that the void of a negotiation's stored agreement is written, clearing ``void_due``."""
        return self._core.void_done(provider_pid)

    async def register(self, worker: str, pid: int, *, provider: str) -> None:
        """Register a worker lifetime, before it creates any ownership."""
        self._core.register(worker, pid, provider=provider)

    async def retire(self, worker: str) -> None:
        """End a worker lifetime; its reservations and claims are orphaned from now on."""
        self._core.retire(worker)

    async def recover(
        self,
        worker: str,
        *,
        held_tokens: frozenset[str],
        held_claims: frozenset[str],
        claim_prefix: str,
        limit: int,
        per_party_limit: int,
        pending: Mapping[str, int],
    ) -> tuple[NegotiationRecord | TransferRecord, ...]:
        """Settle the orphaned reservations and claims, in one step, handing ``worker`` the automatic steps owed."""
        return self._core.recover(
            worker,
            held_tokens=held_tokens,
            held_claims=held_claims,
            claim_prefix=claim_prefix,
            limit=limit,
            per_party_limit=per_party_limit,
            pending=pending,
        )


__all__ = [
    "ClaimUnchanged",
    "DspStateHandler",
    "ProcessLimitReached",
    "SingleProcessMemoryStateHandler",
    "TransitionRejected",
    "assert_transition",
]
