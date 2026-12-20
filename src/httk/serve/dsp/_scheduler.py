"""Bounded, per-party round-robin scheduling of a DSP provider's automatic callbacks.

A provider schedules every automatic callback through one
:class:`CallbackScheduler` per event loop. Pending deliveries wait in per-party
queues and are dispatched round-robin over the parties, one delivery per party
per turn, into at most ``concurrency`` running tasks, of which at most
``per_host`` deliver to one callback host. In its turn, a party sends its
oldest delivery that can start now (its host, and for a background delivery
the background slots, not being full) and that has no older delivery of the
same process still waiting: deliveries of one process keep their order, and a
blocked delivery does not hold up the party's deliveries of other processes.
A party with none that can start is passed over for that turn, so that free
slots go to deliveries that can proceed. Finding it scans the party's queue,
which holds at most its pending live and background deliveries.

Two kinds of delivery are counted apart, each per party and in total: the
callbacks a consumer's request causes (*live*), admitted against the pending
limits before the request changes anything, and the terminations the provider
makes on its own (*background*): those of expired consumers' processes, which
are admitted against the same limits but counted separately, and those after
a failed callback, which are never refused. Background deliveries hold at most
half of the running slots (at least one), so that the other slots are left to
live callbacks; with a single slot the two kinds take turns. A count covers
deliveries admitted but not yet submitted (held until their response is
sent), queued and running.

A scheduler belongs to the event loop that created it: a response batch
admitted on one loop is released into, or given back to, that loop's
scheduler, even when the provider has created another scheduler since.
"""

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Collection
from contextvars import ContextVar
from dataclasses import dataclass

from .errors import ProcessKind
from .models import DspProtocolError

_LOGGER = logging.getLogger(__name__)

MAX_DEFERRALS = 3
"""Most times a delivery that found no capacity is queued again before it is given up."""


class DeferredDelivery(DspProtocolError):
    """Report that a callback found no delivery capacity in time and was never attempted.

    The peer is not at fault: the process is neither marked out of sync nor
    terminated. A callback that did not hold its reservation beforehand has
    released it again.
    """


@dataclass(slots=True, eq=False, kw_only=True)
class Delivery:
    """One automatic callback waiting for, or holding, a dispatch slot.

    :param party: Party whose queue the delivery waits in.
    :param process: ``(kind, providerPid)`` of the process the callback is for.
    :param host: Callback host the delivery connects to, as the callback
        sender keys its per-host limit: the lowercase IDNA host name or address literal.
    :param run: Zero-argument coroutine factory performing one delivery
        attempt; it raises :class:`DeferredDelivery` when the sender had no
        capacity and handles every other outcome itself.
    :param exhausted: Coroutine run with the last :class:`DeferredDelivery`
        once the delivery was deferred :data:`MAX_DEFERRALS` times.
    :param cancelled: Coroutine run when the delivery is dropped at shutdown
        before it started, for a delivery that holds a reservation while it
        waits; ``None`` when it holds none.
    :param background: Whether it is a termination the provider makes on its
        own rather than a callback a consumer's request caused.
    """

    party: str
    process: tuple[ProcessKind, str]
    host: str
    run: Callable[[], Awaitable[None]]
    exhausted: Callable[[DeferredDelivery], Awaitable[None]]
    cancelled: Callable[[], Awaitable[None]] | None = None
    background: bool = False
    deferrals: int = 0
    started: bool = False


_RUNNING: ContextVar[Delivery | None] = ContextVar("httk_serve_dsp_running_delivery", default=None)


def running_delivery() -> Delivery | None:
    """Return the delivery whose dispatch runs the current task, or ``None`` outside a scheduled delivery."""
    return _RUNNING.get()


class _Counts:
    """Pending deliveries of one kind, per party and in total, with the limits that admit them."""

    __slots__ = ("by_party", "per_party", "total", "total_limit")

    def __init__(self, per_party: int, total: int) -> None:
        self.per_party = per_party
        self.total_limit = total
        self.by_party: dict[str, int] = {}
        self.total = 0

    def admits(self, party: str) -> bool:
        """Return whether one more pending delivery of ``party`` stays within both limits."""
        return self.by_party.get(party, 0) < self.per_party and self.total < self.total_limit

    def add(self, party: str, delta: int) -> None:
        """Adjust the count of ``party`` and the total, dropping the party's entry at zero."""
        count = self.by_party.get(party, 0) + delta
        if count:
            self.by_party[party] = count
        else:
            self.by_party.pop(party, None)
        self.total += delta


class CallbackScheduler:
    """Queue and dispatch automatic callbacks fairly over parties, on the event loop that created it.

    :param concurrency: Most deliveries running at once.
    :param per_host: Most deliveries running at once to one callback host.
    :param per_party: Most pending deliveries of one kind one party may be admitted.
    :param total: Most pending deliveries of one kind admitted in total.
    """

    def __init__(self, *, concurrency: int, per_host: int, per_party: int, total: int) -> None:
        self.loop = asyncio.get_running_loop()
        self._concurrency = concurrency
        self._per_host = per_host
        self._background_slots = max(1, concurrency // 2)
        self._live = _Counts(per_party, total)
        self._background = _Counts(per_party, total)
        self._queues: dict[str, deque[Delivery]] = {}
        self._ring: deque[str] = deque()
        self._running: dict[asyncio.Task[bool], Delivery] = {}
        self._running_hosts: dict[str, int] = {}
        self._running_background = 0
        self._processes: dict[tuple[ProcessKind, str], int] = {}

    @property
    def total(self) -> int:
        """Pending live deliveries: admitted and not yet submitted, queued, and running."""
        return self._live.total

    @property
    def background_total(self) -> int:
        """Pending background deliveries: admitted and not yet submitted, queued, and running."""
        return self._background.total

    def background_pending(self) -> dict[str, int]:
        """Return a copy of the pending background deliveries per party, omitting parties with none."""
        return dict(self._background.by_party)

    def pending(self, party: str, *, background: bool = False) -> int:
        """Return the pending deliveries of one kind of one party.

        :param party: Party identifier.
        :param background: Count background rather than live deliveries.
        :return: Admitted and not yet submitted, queued and running deliveries of ``party``.
        """
        return self._counts(background).by_party.get(party, 0)

    def processes(self) -> frozenset[tuple[ProcessKind, str]]:
        """Return the processes with a queued or running delivery."""
        return frozenset(self._processes)

    def busy(self, kind: ProcessKind, provider_pid: str) -> bool:
        """Return whether a process has a delivery held, queued or running.

        :param kind: Process kind.
        :param provider_pid: Provider process identifier.
        :return: Whether a delivery of the process is held by :meth:`hold_process`, queued or running.
        """
        return (kind, provider_pid) in self._processes

    def hold_process(self, process: tuple[ProcessKind, str]) -> None:
        """Mark a process busy for a delivery admitted but not yet submitted.

        Each call is matched by one :meth:`release_process`, after the
        delivery was submitted or when it is given back.

        :param process: ``(kind, providerPid)`` of the process.
        """
        self._processes[process] = self._processes.get(process, 0) + 1

    def release_process(self, process: tuple[ProcessKind, str]) -> None:
        """End one :meth:`hold_process` of a process.

        :param process: ``(kind, providerPid)`` of the process.
        """
        count = self._processes[process] - 1
        if count:
            self._processes[process] = count
        else:
            del self._processes[process]

    def _counts(self, background: bool) -> _Counts:
        return self._background if background else self._live

    def admit(self, party: str, *, background: bool = False) -> bool:
        """Count one more pending delivery of ``party`` if both pending limits of its kind allow it.

        :param party: Party identifier.
        :param background: Admit a background rather than a live delivery.
        :return: Whether the delivery was admitted; nothing changes when not.
        """
        counts = self._counts(background)
        if not counts.admits(party):
            return False
        counts.add(party, 1)
        return True

    def withdraw(self, party: str, *, background: bool = False) -> None:
        """Give back an admission that will not be submitted.

        :param party: Party identifier the admission was counted for.
        :param background: Whether it was a background admission.
        """
        self._counts(background).add(party, -1)

    def submit(self, delivery: Delivery, *, admitted: bool) -> None:
        """Queue a delivery at the back of its party's queue and dispatch what the slots allow.

        :param delivery: Delivery to queue.
        :param admitted: Whether :meth:`admit` already counted it; otherwise it
            is counted now, regardless of the pending limits.
        """
        if not admitted:
            self._counts(delivery.background).add(delivery.party, 1)
        self.hold_process(delivery.process)
        self._append(delivery)
        self._pump()

    def _settled(self, delivery: Delivery) -> None:
        """Forget a delivery that will neither run again nor be queued again."""
        self._counts(delivery.background).add(delivery.party, -1)
        self.release_process(delivery.process)

    def _append(self, delivery: Delivery) -> None:
        """Append a counted delivery to its party's queue, entering the party in the ring if needed."""
        queue = self._queues.get(delivery.party)
        if queue is None:
            queue = self._queues[delivery.party] = deque()
            self._ring.append(delivery.party)
        queue.append(delivery)

    def _remove_party(self, party: str) -> None:
        """Forget an empty party queue and its ring entry."""
        del self._queues[party]
        self._ring.remove(party)

    def _can_start(self, delivery: Delivery) -> bool:
        """Return whether a slot of the delivery's host, and for a background delivery a background slot, is free."""
        if self._running_hosts.get(delivery.host, 0) >= self._per_host:
            return False
        return not delivery.background or self._running_background < self._background_slots

    def _next(self, queue: deque[Delivery]) -> Delivery | None:
        """Take a party's oldest delivery that can start and waits behind none of its process, if any."""
        waiting: set[tuple[ProcessKind, str]] = set()
        for index, delivery in enumerate(queue):
            if delivery.process not in waiting and self._can_start(delivery):
                del queue[index]
                return delivery
            waiting.add(delivery.process)
        return None

    def _pump(self) -> None:
        """Start the next deliveries round-robin while slots are free.

        Each turn goes to the next party in the ring with a delivery that can
        start (see :meth:`_next`); a party without one is passed over, keeping
        its order, and moves behind the others.
        """
        passed = 0
        while len(self._running) < self._concurrency and passed < len(self._ring):
            party = self._ring[0]
            queue = self._queues[party]
            delivery = self._next(queue)
            if delivery is None:
                self._ring.rotate(-1)
                passed += 1
                continue
            passed = 0
            if queue:
                self._ring.rotate(-1)
            else:
                self._ring.popleft()
                del self._queues[party]
            self._start(delivery)

    def _start(self, delivery: Delivery) -> None:
        """Run a delivery in a new task, holding a slot of its host and, if background, a background slot."""
        self._running_hosts[delivery.host] = self._running_hosts.get(delivery.host, 0) + 1
        if delivery.background:
            self._running_background += 1
        task = self.loop.create_task(self._dispatch(delivery))
        self._running[task] = delivery
        task.add_done_callback(self._finished)

    async def _dispatch(self, delivery: Delivery) -> bool:
        """Run one delivery attempt; return whether it is to be queued again."""
        _RUNNING.set(delivery)
        delivery.started = True
        try:
            await delivery.run()
        except DeferredDelivery as deferred:
            if delivery.deferrals < MAX_DEFERRALS:
                delivery.deferrals += 1
                delivery.started = False
                return True
            try:
                await asyncio.shield(delivery.exhausted(deferred))
            except Exception:
                _LOGGER.exception("settling an undeliverable DSP callback failed")
        return False

    def _finished(self, task: asyncio.Task[bool]) -> None:
        """Account a settled dispatch task, queue its delivery again if deferred, and refill the slots."""
        delivery = self._running.pop(task)
        count = self._running_hosts[delivery.host] - 1
        if count:
            self._running_hosts[delivery.host] = count
        else:
            del self._running_hosts[delivery.host]
        if delivery.background:
            self._running_background -= 1
        again = not task.cancelled() and task.exception() is None and task.result()
        if again:
            self._append(delivery)
        else:
            self._settled(delivery)
        self._pump()

    async def drain(self) -> None:
        """Wait until no delivery is queued or running."""
        while self._running or self._queues:
            if self._running:
                await asyncio.gather(*tuple(self._running), return_exceptions=True)
            else:
                self._pump()
            await asyncio.sleep(0)

    async def _drop(self, selected: Callable[[Delivery], bool]) -> tuple[list[Delivery], int]:
        """Remove the selected queued deliveries, cancel the selected running ones, and wait for them.

        Repeats until none is left, since a delivery deferred meanwhile is
        queued again. Returns every selected delivery that never started, and
        how many queued deliveries were removed and running ones cancelled.
        """
        unstarted: list[Delivery] = []
        dropped = 0
        while True:
            for party in tuple(self._queues):
                queue = self._queues[party]
                kept = deque(delivery for delivery in queue if not selected(delivery))
                for delivery in queue:
                    if selected(delivery):
                        unstarted.append(delivery)
                        self._settled(delivery)
                        dropped += 1
                if kept:
                    self._queues[party] = kept
                else:
                    self._remove_party(party)
            running = [(task, delivery) for task, delivery in self._running.items() if selected(delivery)]
            if not running:
                break
            dropped += len(running)
            for task, _delivery in running:
                task.cancel()
            await asyncio.gather(*(task for task, _delivery in running), return_exceptions=True)
            # A task cancelled before its first step never ran its delivery. One that
            # finished deferred meanwhile is queued again and found by the next pass.
            unstarted.extend(delivery for task, delivery in running if task.cancelled() and not delivery.started)
            await asyncio.sleep(0)
        self._pump()
        return unstarted, dropped

    async def cancel(self) -> None:
        """Drop every queued delivery and cancel every running one, settling reservations held while waiting.

        A delivery that never started and holds a reservation gets its
        ``cancelled`` coroutine; a running delivery settles its own
        reservation when it is cancelled.
        """
        unstarted, _dropped = await self._drop(lambda _delivery: True)
        for delivery in unstarted:
            if delivery.cancelled is not None:
                try:
                    await asyncio.shield(delivery.cancelled())
                except Exception:
                    _LOGGER.exception("settling a cancelled DSP callback failed")

    async def abandon(self, processes: Collection[tuple[ProcessKind, str]]) -> int:
        """Drop the queued and cancel the running deliveries of the given processes, settling nothing.

        For processes about to be evicted: their reservations disappear with them.
        A delivery still held for its response (:meth:`hold_process`) is
        neither queued nor running, so it is not touched.

        :param processes: ``(kind, providerPid)`` keys of the processes.
        :return: Number of queued deliveries dropped and running ones cancelled;
            ``0`` when nothing was awaited.
        """
        _unstarted, dropped = await self._drop(lambda delivery: delivery.process in processes)
        return dropped


__all__ = ["MAX_DEFERRALS", "CallbackScheduler", "DeferredDelivery", "Delivery", "running_delivery"]
