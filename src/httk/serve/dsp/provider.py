"""In-memory business implementation of the constrained DSP provider."""

import asyncio
import contextvars
import hashlib
import itertools
import json
import logging
import os
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from types import MappingProxyType
from typing import Any
from urllib.parse import quote
from uuid import UUID, uuid4

from httk.store import EntryStore

from httk.serve.http.identifiers import is_visible_ascii_identifier, urn_uuid, xsd_utc_timestamp
from httk.serve.http.limits import resolve_limits
from httk.serve.http.webhook import (
    CallbackCapacityError,
    PinnedHttpsJsonPoster,
    WebhookTransportError,
    callback_host,
    check_callback_url,
    deliver_with_retries,
)

from ._scheduler import CallbackScheduler, DeferredDelivery, Delivery, running_delivery
from .agreements import (
    DspAgreementEntry,
    DspAgreementRecord,
    _agreement_row,
    _agreement_rows,
    _stored_agreement,
)
from .authentication import ConsumerAuthenticator
from .callbacks import CallbackSender, CallbackTransportError, DefaultCallbackSender, callback_url
from .catalogue import (
    DspCataloguePolicy,
    DspCatalogueRepresentation,
    MinimalDspCataloguePolicy,
)
from .config import (
    DSP_CONTEXT,
    DspProviderConfig,
    DspPublicationEntry,
    DspPublicationRecord,
    _https_url,
)
from .errors import ProcessKind, _AuthorizationExpired, _RetryAfter, process_not_found
from .limits import DEFAULT_DSP_LIMITS, DspLimits
from .models import (
    AgreementRecord,
    CatalogueProfile,
    DatasetProfile,
    DspProtocolError,
    DspTransitionSuperseded,
    ErrorKind,
    FrozenJsonValue,
    JsonValue,
    NegotiationRecord,
    TransferRecord,
    freeze_json,
    thaw_json,
)
from .multiprocess import DSP_STATE_MANAGER_VARIABLE, MultiprocessMemoryStateHandler, _complete, _ConnectionLost
from .serializers import (
    serialize_agreement,
    serialize_negotiation,
    serialize_transfer,
    version_document,
)
from .state import (
    ClaimUnchanged,
    DspStateHandler,
    ProcessLimitReached,
    SingleProcessMemoryStateHandler,
    TransitionRejected,
    _CallbackPending,
    _ProviderMismatch,
    assert_transition,
)

type UuidFactory = Callable[[], UUID | str]
type UtcClock = Callable[[], datetime]
type _ClaimedCallback = Callable[[str], Awaitable[None]]

_EXPIRED_CODE = "authorization-expired"
_EXPIRED_REASON = "the consumer's authorization expired"

_PROCESSES_REASON = "too many processes are retained; retry later"
_CALLBACKS_REASON = "too many callbacks are pending; retry later"
_CAPACITY_REASON = "callback delivery capacity is exhausted"
_UNAVAILABLE_REASON = "the provider is restarting its callback worker; retry the request"
_LOST_REASON = "callback delivery was lost with the provider worker sending it"
_STORE_REASON = "the agreement store is unavailable; retry later"
_PENDING_REASON = "a callback of this process is being delivered; retry shortly"
_WAIT_LIMIT = "pending_callback_wait_seconds"
_PENDING_RETRY_AFTER = 1
"""``Retry-After``, in seconds, of a consumer message refused while a callback of its process stays in flight."""
_PENDING_POLLS = (0.01, 0.2)
"""First and longest pause, in seconds, between two tries of a consumer message waiting for a callback in flight."""
_STORE_CODE = "agreement-store-unavailable"

_AGREEMENT_STORE_DELAYS = (10.0, 20.0)
"""Seconds waited before the second and the third try to store a finalized agreement."""

_LOGGER = logging.getLogger(__name__)

_PAGE_NUMBER = re.compile(r"0|[1-9][0-9]{0,17}", re.ASCII)
"""A canonical page number, short enough to convert without hitting the integer-string limit."""

_CALLBACK_REASON = "callbackAddress must be an admissible HTTPS URL of bounded length"

_TERMINAL_STATES: Mapping[ProcessKind, frozenset[str]] = {
    "negotiation": frozenset({"FINALIZED", "TERMINATED"}),
    "transfer": frozenset({"COMPLETED", "TERMINATED"}),
}


def catalogue_fingerprint(document: Mapping[str, JsonValue]) -> str:
    """Return the snapshot fingerprint of a complete catalogue document.

    :param document: Complete, unpaginated catalogue document.
    :return: The first 32 hexadecimal digits of the SHA-256 of its canonical JSON.
    """
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


@dataclass(slots=True)
class _AutomaticBatch:
    """Hold admitted automatic callbacks for one response's post-send hook, with the scheduler that admitted them."""

    deliveries: list[tuple[CallbackScheduler, Delivery]] = field(default_factory=list)


class _Admission:
    """One automatic callback's admission to the scheduler, taken just before the state change it follows.

    It also carries the claim the state change is asked to set, from just
    before that call until :meth:`DspProvider._schedule` takes both over or
    :meth:`DspProvider._give_back` settles them.

    :param scheduler: Scheduler of the running event loop.
    :param kind: DSP area of the request, for the refusal.
    :param party: Party whose callback it is.
    """

    __slots__ = ("_kind", "claim", "held", "party", "scheduler")

    def __init__(self, scheduler: CallbackScheduler, kind: ErrorKind, party: str) -> None:
        self.scheduler = scheduler
        self._kind: ErrorKind = kind
        self.party = party
        self.held = False
        self.claim: str | None = None

    def take(self, provider_pid: str | None = None, consumer_pid: str | None = None) -> None:
        """Count the callback as pending, or refuse with ``429 too-many-callbacks``; synchronous."""
        if not self.scheduler.admit(self.party):
            raise DspProtocolError(
                self._kind,
                429,
                _CALLBACKS_REASON,
                code="too-many-callbacks",
                provider_pid=provider_pid,
                consumer_pid=consumer_pid,
            )
        self.held = True

    def withdraw(self) -> None:
        """Give the admission back when its callback will not be scheduled after all; idempotent."""
        if self.held:
            self.held = False
            self.scheduler.withdraw(self.party)


async def _in_thread[T](call: Callable[[], T]) -> T:
    """Run a blocking store call on the loop's default executor; once started, it completes even if cancelled.

    A plain future of :meth:`~asyncio.loop.run_in_executor`, as
    :func:`asyncio.to_thread` makes, but not wrapped in a task, which the
    teardown of :func:`asyncio.run` would cancel before the call completes.
    """
    loop = asyncio.get_running_loop()
    return await _complete(loop.run_in_executor(None, contextvars.copy_context().run, call))


def _at_shutdown() -> bool:
    """Return whether the current task runs a scheduled delivery cancelled at the shutdown of its worker."""
    delivery = running_delivery()
    return delivery is not None and delivery.shutdown


def _message_object(message: object, kind: ErrorKind) -> dict[str, object]:
    """Copy a plain protocol message or raise a classified bad-request error."""
    if not isinstance(message, dict):
        raise DspProtocolError(kind, 400, "message must be a JSON object", code="invalid-message")
    if any(not isinstance(key, str) for key in message):
        raise DspProtocolError(kind, 400, "message object keys must be strings", code="invalid-message")
    return dict(message)


def _required_identifier(message: Mapping[str, object], name: str, kind: ErrorKind, max_length: int) -> str:
    """Read one consumer-supplied identifier field or raise a fixed-text ``invalid-message`` error."""
    value = message.get(name)
    if not is_visible_ascii_identifier(value, max_length):
        raise DspProtocolError(
            kind,
            400,
            f"{name} must be a non-empty visible-ASCII identifier of bounded length",
            code="invalid-message",
        )
    assert isinstance(value, str)
    return value


def _validate_common_message(message: Mapping[str, object], type_name: str, kind: ErrorKind) -> None:
    """Validate the official protected context and concrete DSP message type."""
    context = message.get("@context")
    if not isinstance(context, list) or DSP_CONTEXT not in context:
        raise DspProtocolError(kind, 400, "@context must include the official DSP context", code="invalid-context")
    if message.get("@type") != type_name:
        raise DspProtocolError(kind, 400, f"@type must be {type_name}", code="invalid-message")


def _party(consumer: object) -> str:
    """Require an authenticated party identifier supplied by the caller."""
    if not isinstance(consumer, str) or consumer == "":
        raise TypeError("consumer must be a non-empty string")
    return consumer


def _expiry(value: object) -> datetime | None:
    """Require ``None`` or an aware datetime for a party's authentication expiry."""
    if value is not None and (not isinstance(value, datetime) or value.utcoffset() is None):
        raise TypeError("consumer_expires_at must be None or an aware datetime")
    return None if value is None else value.astimezone(UTC)


def _callback_host(address: str) -> str:
    """Return the host of a stored callback address as the default callback sender keys its per-host limit.

    That key is the lowercase IDNA host name or address literal. Every stored
    address passed the same parse at admission; the address itself serves as
    the key should it not.
    """
    try:
        return callback_host(address)
    except WebhookTransportError:
        return address


def _path_segment(text: str) -> bool:
    """Return whether a provider process identifier routes as one request path segment."""
    return "/" not in text and not any(ord(character) < 0x20 or ord(character) == 0x7F for character in text)


def _https_callback(value: object, kind: ErrorKind, *, max_length: int, allow_private_addresses: bool) -> str:
    """Admit the HTTPS callback base URL supplied by a consumer, without resolving its host.

    In order: at most ``max_length`` characters; an absolute HTTPS URL; and
    :func:`httk.serve.http.webhook.check_callback_url`, the callback poster's
    own parse plus, unless ``allow_private_addresses``, its refusal of rejected
    host literals, local host names and numeric IPv4 shorthands. A host name
    that resolves to a rejected address is refused only when a callback is
    sent. Every refusal carries the same fixed reason.
    """
    if not isinstance(value, str) or not 0 < len(value) <= max_length:
        raise DspProtocolError(kind, 400, _CALLBACK_REASON, code="invalid-callback")
    try:
        callback = _https_url("callbackAddress", value, reject_query=True)
        check_callback_url(callback, allow_private_addresses=allow_private_addresses)
    except (ValueError, WebhookTransportError) as error:
        raise DspProtocolError(kind, 400, _CALLBACK_REASON, code="invalid-callback") from error
    return callback


class DspProvider:
    """Serve a live dataset catalogue and manage non-durable DSP processes.

    Business methods accept and return only ordinary JSON dictionaries; a thin
    HTTP adapter is responsible for route and response-code presentation.

    The provider runs in one of two modes. Without ``authenticator`` it is
    catalogue-only: it serves version discovery, the catalogue and its datasets,
    its access service does not claim the DSP specification, and every
    negotiation and transfer method raises :class:`RuntimeError`. With
    ``authenticator`` every negotiation, agreement and transfer is bound to the
    consumer party the authenticator identifies: an agreement's ``assignee`` is
    that party, and only that party can see, advance or transfer under its
    processes and agreements. Every consumer-facing method therefore takes the
    authenticated party identifier ``consumer``; for any other party a process
    or agreement does not exist, and the same uniform not-found error
    (:func:`~httk.serve.dsp.errors.process_not_found`) answers both cases. The
    access service then also claims
    :data:`~httk.serve.dsp.config.DSP_2025_1_SPECIFICATION`, and the version
    entry advertises the authenticator's ``auth`` object.

    A dataset published with the provider's own ``service_id`` as its
    ``access_service_id`` is protected: it has no download URL, and each start
    of a transfer of it carries a new per-transfer data credential that the
    data plane of :func:`~httk.serve.dsp.data_plane.create_data_plane_app`
    accepts through :meth:`authorize_data_access`.

    Process state is held by the state handler, in memory, and is lost at a
    full restart. With ``agreement_store`` the agreements of parties that never
    expire are durable: each is written to the store before its finalization
    is announced, and voided there once its negotiation is terminated, so
    that after a restart, or an eviction, the store decides whether it is
    still valid. Callback transitions are never committed until a peer
    acknowledges a 2xx response, except the termination of an expired
    consumer's process.

    Untrusted parties are bounded by :attr:`limits`. A request that would
    store a process beyond ``processes_per_party`` retained processes of its
    party or ``processes`` in total, or schedule an automatic callback beyond
    ``pending_callbacks_per_party`` pending callbacks of its party or
    ``pending_callbacks`` in total, is refused with ``429`` and stores nothing.
    Automatic callbacks wait in per-party queues and are delivered round-robin
    over the parties, at most ``callback_concurrency`` at a time and at most
    ``callback_concurrency_per_host`` to one callback host. In its turn a
    party sends its oldest callback that can start and waits behind no
    callback of the same process, so that callbacks to a slow host hold up
    neither other parties nor the party's callbacks of other processes. The
    terminations the provider makes on its own (of an expired consumer's
    process, or after a failed callback) are counted apart from the
    consumers' callbacks and hold at most half of the delivery slots (at
    least one), leaving the others to consumers' callbacks.
    :meth:`evict_records` removes old terminal processes, and every record of
    a party some time after it expired.

    A consumer message that arrives while a provider callback of the same
    process is still being delivered, so that its transition is not yet
    known to be valid, waits for that callback to be committed or to fail,
    and is then answered as it would have been after it: a consumer may send
    its next message as soon as it has acknowledged the callback, which the
    provider commits only once the acknowledgement has arrived. The wait
    tries the message again with pauses growing from 10 ms to 200 ms, for at
    most ``pending_callback_wait_seconds``; a message whose process still has
    a callback in flight then is refused with the retryable ``429
    service-unavailable``, answered with ``Retry-After: 1``; a bound of ``0``
    refuses it at once. A verification and a resume may wait twice, before
    their checks and to commit. A consumer termination that finds the process
    terminated once it has waited succeeds, and a party that expired while
    its message waited is refused as an expired party. Each worker lets one
    message per process and ``pending_callback_waiters_per_party`` per party
    wait at once, and refuses another one that would wait in the same way at
    once.

    A process created with ``consumer_expires_at`` belongs to a party that can
    no longer authenticate from that time on, and so can no longer reach it.
    :meth:`terminate_expired` then terminates it as the provider: it stops the
    process and sends the consumer the termination message, and when that
    callback fails or is cancelled, the process is terminated locally all the
    same and recorded as out of sync. Finalized negotiations and their
    agreements stay until :meth:`evict_records` removes them, but their party
    can no longer use them. This relies on
    the authenticator's contract that
    :attr:`~httk.serve.dsp.authentication.AuthenticatedParty.expires_at` is
    final for the party: an authenticator must not report the expiry of one
    renewable credential, or the party's processes are terminated while it can
    still authenticate. :meth:`sweep_expired` runs it periodically; the application of
    :func:`~httk.serve.dsp.api.create_dsp_app` runs that sweep while it runs.

    :param config: Validated fixed provider configuration.
    :param store: Caller-owned entry store containing the DSP publication
        family. Exactly one of ``store`` and ``publications`` is required.
    :param publications: Inline dataset and service publication envelopes.
        Exactly one of ``publications`` and ``store`` is required.
    :param catalogue_policy: Optional replaceable catalogue requirements and
        serialization policy. The built-in minimal policy is used by default.
    :param authenticator: Consumer authenticator binding negotiation and
        transfer requests to parties; ``None`` makes the provider catalogue-only.
    :param automatic_progression: Whether provider transitions run
        automatically after each accepted request. The public
        :attr:`automatic_progression` attribute may be changed between requests.
    :param callback_sender: Optional asynchronous callback transport. Supplying
        one bypasses default network policy and is useful for deterministic tests;
        it is used as given, and only the provider's scheduler bounds what it
        is given to send. Without one, the provider builds a
        :class:`~httk.serve.http.webhook.PinnedHttpsJsonPoster`
        bounded by the ``callback_concurrency`` and
        ``callback_concurrency_per_host`` limits, which is closed (and
        replaced) when the last running application of
        :func:`~httk.serve.dsp.api.create_dsp_app` for this provider shuts down.
    :param uuid_factory: Optional source for provider and agreement identifiers.
        A provider process identifier it yields must be usable as one request
        path segment; otherwise the request that needs it fails with
        :class:`RuntimeError` before anything is stored.
    :param utc_clock: Optional UTC clock, returning aware datetimes, used for
        agreement timestamps, for the time a process becomes terminal, and to
        decide which consumers have expired and which records are evicted.
    :param expiry_sweep_interval: Positive time between two runs of
        :meth:`evict_records` and :meth:`terminate_expired` in
        :meth:`sweep_expired`. Each run walks every process record in one
        state step, so very short intervals cost CPU.
    :param shutdown_drain: Longest time the shutdown of the provider's last
        running application of :func:`~httk.serve.dsp.api.create_dsp_app`
        waits for its queued and running automatic callbacks to be delivered,
        about one delivery attempt cycle by default. What is not delivered in
        time is cancelled and left owed in the state handler, where a later
        sweep of a provider sharing the handler, or of this one when its
        application starts again, takes it over.
    :param limits: Partial :class:`~httk.serve.dsp.limits.DspLimits`; omitted
        keys keep their :data:`~httk.serve.dsp.limits.DEFAULT_DSP_LIMITS` values.
    :param state: State handler holding the provider's negotiations, transfers
        and agreements. By default, with ``authenticator``, a
        :class:`~httk.serve.dsp.multiprocess.MultiprocessMemoryStateHandler`
        of the :class:`~httk.serve.dsp.multiprocess.DspStateManager` that
        :data:`~httk.serve.dsp.multiprocess.DSP_STATE_MANAGER_VARIABLE` names,
        which the application lifespan of
        :func:`~httk.serve.dsp.api.create_dsp_app` connects to; a server of one
        process, and a provider used as a library without that lifespan, pass
        a :class:`~httk.serve.dsp.state.SingleProcessMemoryStateHandler`.
        Without ``authenticator`` the provider holds no process state, and the
        default is a single-process handler. The lifespan opens the handler at
        every start; it closes a default handler when the provider's last
        running application has stopped, but never one given here, which may
        serve other providers and which its caller closes. The state of a
        handler, and so of a manager, belongs to one provider: the binding is
        by ``service_id`` and is enforced when a worker registers, at
        lifespan startup. Serve each authenticated provider from a server of
        its own, with its own
        :class:`~httk.serve.dsp.multiprocess.DspStateManager`.
    :param agreement_store: Writable entry store holding the
        :class:`~httk.serve.dsp.agreements.DspAgreementEntry` family, in which
        the provider keeps the finalized agreements of parties that never
        expire (``consumer_expires_at`` is ``None``); an expiring party's
        agreements are never stored, and a request presenting an expiring
        credential never reads the store. Construct the store (or upgrade it)
        in the parent process before the server's workers start, which
        creates its metadata; each worker then constructs it on the existing
        file, and its record table is created at the first save. Without one,
        an authenticated provider warns at startup and at its first
        finalization of such an agreement that its agreements are lost at a
        restart.
    :param allow_private_callback_addresses: Admit callback addresses whose
        host is a private, loopback or other rejected address literal,
        ``localhost`` or a numeric IPv4 shorthand, and let the default callback
        sender dial private addresses; for tests and closed networks only.
    :raises TypeError: If an argument has the wrong type, ``authenticator``
        lacks the authenticator interface, or a limit is not an ``int``.
    :raises ValueError: If not exactly one publication source is configured,
        ``store`` lacks the publication family, ``agreement_store`` lacks the
        agreement family or is given without ``authenticator``, ``expiry_sweep_interval`` is
        not positive, ``shutdown_drain`` is negative, or ``limits`` names an
        unknown limit or a non-positive value (a negative one for
        ``pending_callback_wait_seconds``).
    """

    def __init__(
        self,
        config: DspProviderConfig,
        *,
        store: EntryStore | None = None,
        publications: Iterable[DspPublicationRecord] | None = None,
        catalogue_policy: DspCataloguePolicy | None = None,
        authenticator: ConsumerAuthenticator | None = None,
        automatic_progression: bool = True,
        callback_sender: CallbackSender | None = None,
        uuid_factory: UuidFactory = uuid4,
        utc_clock: UtcClock | None = None,
        expiry_sweep_interval: timedelta = timedelta(minutes=1),
        shutdown_drain: timedelta = timedelta(seconds=45),
        limits: DspLimits | None = None,
        state: DspStateHandler | None = None,
        agreement_store: EntryStore | None = None,
        allow_private_callback_addresses: bool = False,
    ) -> None:
        if not isinstance(config, DspProviderConfig):
            raise TypeError("config must be a DspProviderConfig")
        # The shared resolution admits positive values only; a wait of 0 (none) is resolved here.
        given: Mapping[str, object] | None = limits
        wait: int | None = None
        if isinstance(given, Mapping) and _WAIT_LIMIT in given:
            value = given[_WAIT_LIMIT]
            if type(value) is not int:
                raise TypeError(f"limit {_WAIT_LIMIT!r} must be an int")
            if value < 0:
                raise ValueError(f"limit {_WAIT_LIMIT!r} must not be negative")
            wait = value
            given = {key: item for key, item in given.items() if key != _WAIT_LIMIT}
        resolved_limits = resolve_limits(given, DEFAULT_DSP_LIMITS)
        if wait is not None:
            resolved_limits = MappingProxyType({**resolved_limits, _WAIT_LIMIT: wait})
        if not isinstance(allow_private_callback_addresses, bool):
            raise TypeError("allow_private_callback_addresses must be a bool")
        if authenticator is not None and (
            not callable(getattr(authenticator, "authenticate", None))
            or not callable(getattr(authenticator, "challenge", None))
            or not isinstance(getattr(authenticator, "auth", None), Mapping)
        ):
            raise TypeError("authenticator must provide an auth mapping and authenticate and challenge methods")
        if not isinstance(automatic_progression, bool):
            raise TypeError("automatic_progression must be a bool")
        if not callable(uuid_factory):
            raise TypeError("uuid_factory must be callable")
        if utc_clock is not None and not callable(utc_clock):
            raise TypeError("utc_clock must be callable")
        if not isinstance(expiry_sweep_interval, timedelta):
            raise TypeError("expiry_sweep_interval must be a timedelta")
        if expiry_sweep_interval <= timedelta(0):
            raise ValueError("expiry_sweep_interval must be positive")
        if not isinstance(shutdown_drain, timedelta):
            raise TypeError("shutdown_drain must be a timedelta")
        if shutdown_drain < timedelta(0):
            raise ValueError("shutdown_drain must not be negative")
        if state is not None and not isinstance(state, DspStateHandler):
            raise TypeError("state must be a DspStateHandler")
        if catalogue_policy is not None and not isinstance(catalogue_policy, DspCataloguePolicy):
            raise TypeError("catalogue_policy must implement DspCataloguePolicy")
        if (store is None) == (publications is None):
            raise ValueError("configure exactly one publication source: store or publications")
        if store is not None:
            if not isinstance(store, EntryStore):
                raise TypeError("store must implement EntryStore")
            layout = next((item for item in store.entry_layout if item.family is DspPublicationEntry), None)
            if layout is None:
                raise ValueError("store is not configured with DspPublicationEntry")
            if layout.records != (DspPublicationRecord,):
                raise ValueError("DspPublicationEntry must be mapped solely to DspPublicationRecord in this store")
        if agreement_store is not None:
            if not isinstance(agreement_store, EntryStore) or not callable(getattr(agreement_store, "save", None)):
                raise TypeError("agreement_store must be a writable EntryStore")
            if authenticator is None:
                raise ValueError(
                    "agreement_store requires an authenticator: a catalogue-only provider has no agreements"
                )
            layout = next((item for item in agreement_store.entry_layout if item.family is DspAgreementEntry), None)
            if layout is None:
                raise ValueError("agreement_store is not configured with DspAgreementEntry")
            if layout.records != (DspAgreementRecord,):
                raise ValueError("DspAgreementEntry must be mapped solely to DspAgreementRecord in this store")
        if publications is not None:
            try:
                inline = tuple(DspPublicationRecord.from_obj(item) for item in publications)
            except TypeError as error:
                raise TypeError("publications must be an iterable of DspPublicationRecord values") from error
        else:
            inline = None
        self.config = config
        self._authenticator = authenticator
        self.automatic_progression = automatic_progression
        self.catalogue_policy = MinimalDspCataloguePolicy() if catalogue_policy is None else catalogue_policy
        self._store = store
        self._agreement_store = agreement_store
        # Each warning of agreements not stored is logged once per provider.
        self._warned_no_agreement_store = False
        self._warned_unstored_agreement = False
        self._inline_publications = inline
        self._limits = resolved_limits
        self._owns_state = state is None
        if state is None:
            state = (
                SingleProcessMemoryStateHandler()
                if authenticator is None
                else MultiprocessMemoryStateHandler.from_environment()
            )
        self._state: DspStateHandler = state
        # Reservation and claim tokens are minted here, unique to this provider object.
        # The worker id names one registration lifetime in the state handler, registered
        # lazily before its first token; ended lifetimes wait in _retiring to be retired.
        # _new_lifetime also sets _worker_pid, the process the worker id was minted in,
        # and the held sets: what this worker holds in the shared state, exactly, the
        # reservation tokens and claims it has not settled yet.
        self._tokens = itertools.count(1)
        self._retiring: set[str] = set()
        self._new_lifetime()
        self._allow_private_callback_addresses = allow_private_callback_addresses
        self._default_sender: PinnedHttpsJsonPoster | None = None
        if callback_sender is None:
            self._default_sender = self._new_default_sender()
            callback_sender = self._default_sender
        self._sender: CallbackSender = callback_sender
        self._running_applications = 0
        self._stopping_applications = 0
        self._uuid_factory = uuid_factory
        self._utc_clock = utc_clock if utc_clock is not None else lambda: datetime.now(UTC)
        self._expiry_sweep_seconds = expiry_sweep_interval.total_seconds()
        self._shutdown_drain_seconds = shutdown_drain.total_seconds()
        self._callback_scheduler: CallbackScheduler | None = None
        # The consumer messages of this worker waiting for a callback in flight: their processes, and their
        # number per party (design: one per process and pending_callback_waiters_per_party per party).
        self._callback_waits: set[tuple[ProcessKind, str]] = set()
        self._callback_waiters: dict[str, int] = {}

    @property
    def limits(self) -> Mapping[str, int]:
        """Read-only resolved :class:`~httk.serve.dsp.limits.DspLimits`, every key present."""
        return self._limits

    def _new_default_sender(self) -> PinnedHttpsJsonPoster:
        """Build the provider-owned callback poster, bounded by the callback limits."""
        return DefaultCallbackSender(
            max_concurrency=self._limits["callback_concurrency"],
            max_concurrency_per_host=self._limits["callback_concurrency_per_host"],
            allow_private_addresses=self._allow_private_callback_addresses,
        )

    def _application_started(self) -> None:
        """Count one more running serving application of this provider."""
        self._running_applications += 1

    async def _open_state(self) -> None:
        """Open the state handler at an application's startup, refusing a deployment that cannot serve the DSP.

        A provider with an authenticator also registers its worker lifetime,
        which binds the handler's state to this provider.

        :raises RuntimeError: If the handler cannot open; if an explicit
            single-process handler of a provider with an authenticator runs in
            a worker among several, which
            :data:`~httk.serve.dsp.multiprocess.DSP_STATE_MANAGER_VARIABLE`
            shows; if a multiprocess handler could not read a shared secret,
            or its provider's authenticator reports ``key_is_generated``, a
            key of the worker's own; or if the state belongs to another
            provider.
        """
        state = self._state
        await state.open()
        if (
            self._authenticator is not None
            and isinstance(state, SingleProcessMemoryStateHandler)
            and DSP_STATE_MANAGER_VARIABLE in os.environ
        ):
            raise RuntimeError(
                f"{DSP_STATE_MANAGER_VARIABLE} is set, so this process is one of several workers of a "
                "DspStateManager, but the DSP provider keeps its state in a SingleProcessMemoryStateHandler "
                "of its own: use the default MultiprocessMemoryStateHandler"
            )
        if isinstance(state, MultiprocessMemoryStateHandler):
            state.raise_recorded_error()
            if getattr(self._authenticator, "key_is_generated", False):
                raise RuntimeError(
                    "the DSP provider's authenticator drew a key of this worker's own, so another worker rejects "
                    "its tokens: pass AnonymousSessions(key=MultiprocessMemoryStateHandler.from_environment()"
                    '.shared_secret("anonymous-sessions")) or a key of your own'
                )
        if self._authenticator is not None:
            try:
                await self._lifetime()
            except _ProviderMismatch as error:
                remedy = (
                    "serve each authenticated provider from a server of its own, with its own DspStateManager"
                    if isinstance(state, MultiprocessMemoryStateHandler)
                    else "give each provider a state handler of its own"
                )
                raise RuntimeError(f"cannot register this DSP provider: {error}; {remedy}") from error
            if self._agreement_store is None and not self._warned_no_agreement_store:
                self._warned_no_agreement_store = True
                _LOGGER.warning(
                    "the DSP provider has no agreement_store: the finalized agreements of parties that never "
                    "expire are lost at a restart"
                )

    def _application_stopping(self) -> bool:
        """Count one more serving application beginning to stop; return whether it is the last still running."""
        self._stopping_applications += 1
        return self._stopping_applications == self._running_applications

    def _application_stopped(self) -> None:
        """Count one serving application less, closing the own poster after the last."""
        self._stopping_applications -= 1
        self._running_applications -= 1
        if self._running_applications == 0:
            self._close_default_sender()

    def _close_default_sender(self) -> None:
        """Close the provider-owned callback poster at shutdown and put a fresh one in its place.

        A poster closes for good, so the replacement keeps the provider usable
        after an application restarts. A caller-supplied sender is left alone.
        """
        poster = self._default_sender
        if poster is None:
            return
        self._default_sender = self._new_default_sender()
        self._sender = self._default_sender
        poster.close()

    def _identifier(self, message: Mapping[str, object], name: str, kind: ErrorKind) -> str:
        """Read one consumer-supplied identifier field within the ``identifier_length`` limit."""
        return _required_identifier(message, name, kind, self._limits["identifier_length"])

    def _callback_address(self, value: object, kind: ErrorKind) -> str:
        """Admit a consumer-supplied callback address within the ``url_length`` limit."""
        return _https_callback(
            value,
            kind,
            max_length=self._limits["url_length"],
            allow_private_addresses=self._allow_private_callback_addresses,
        )

    def _scheduler(self) -> CallbackScheduler:
        """Return the automatic-callback scheduler of the running event loop, created on first use there.

        A scheduler belongs to one loop; one of a previous loop is dropped with
        whatever it still held, which that loop can no longer run.
        """
        scheduler = self._current_scheduler()
        if scheduler is None:
            if self._callback_scheduler is not None:
                # A new loop ends this worker's registration lifetime: what the old
                # scheduler still owed stays claimed or reserved under the old worker
                # id, which is retired, so recovery settles it.
                self._end_lifetime()
            scheduler = self._callback_scheduler = CallbackScheduler(
                concurrency=self._limits["callback_concurrency"],
                per_host=self._limits["callback_concurrency_per_host"],
                per_party=self._limits["pending_callbacks_per_party"],
                total=self._limits["pending_callbacks"],
            )
        return scheduler

    def _current_scheduler(self) -> CallbackScheduler | None:
        """Return the scheduler of the running event loop, if one was created there."""
        scheduler = self._callback_scheduler
        if scheduler is None or scheduler.loop is not asyncio.get_running_loop():
            return None
        return scheduler

    def _admission(self, kind: ErrorKind, consumer: str) -> _Admission | None:
        """Prepare the admission of one automatic callback, or ``None`` without automatic progression."""
        return _Admission(self._scheduler(), kind, consumer) if self.automatic_progression else None

    def _now(self) -> datetime:
        """Read the provider's clock, requiring an aware datetime."""
        now = self._utc_clock()
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise TypeError("utc_clock must return an aware datetime")
        return now.astimezone(UTC)

    def _settled_at(self, kind: ProcessKind, state: str | None) -> datetime | None:
        """Return the time to record for a process settling into ``state``: the clock's, on entry to a terminal state.

        Read before the settlement, so that a failing clock never keeps it
        from happening: the failure is logged and the process's terminal time
        is left unset, until :meth:`evict_records` sets it.
        """
        if state not in _TERMINAL_STATES[kind]:
            return None
        try:
            return self._now()
        except Exception:
            _LOGGER.exception(
                "utc_clock failed while a DSP %s process became terminal; its terminal time is left unset", kind
            )
            return None

    def _next_identifier(self) -> str:
        """Render the next process identifier, restating the DSP factory contract on failure."""
        try:
            return urn_uuid(self._uuid_factory())
        except RuntimeError as error:
            raise RuntimeError("uuid_factory returned an invalid identifier") from error

    def _new_provider_pid(self) -> str:
        """Allocate a provider process identifier that routes as one path segment."""
        provider_pid = self._next_identifier()
        if not _path_segment(provider_pid):
            raise RuntimeError("provider process identifiers must be a single path segment without control characters")
        return provider_pid

    def _new_lifetime(self) -> None:
        """Start a fresh, unregistered lifetime of this process, holding nothing."""
        self._worker = secrets.token_hex(8)
        self._worker_pid = os.getpid()
        self._registered = False
        self._held_tokens: set[str] = set()
        self._held_claims: set[str] = set()

    def _forked(self) -> bool:
        """Start a fresh lifetime if this process is a fork of the one the current lifetime was minted in.

        The lifetimes a forked child inherits stay its parent's: they are
        neither used nor retired here.
        """
        if self._worker_pid == os.getpid():
            return False
        self._retiring = set()
        self._new_lifetime()
        return True

    def _end_lifetime(self) -> None:
        """End the current registration lifetime: it is to be retired, and a fresh worker id holding nothing follows."""
        if not self._forked():
            self._retiring.add(self._worker)
            self._new_lifetime()

    async def _retire_ended(self) -> None:
        """Try once to retire each ended lifetime; one that fails, logged, or is cancelled is retried by a later call.

        Called at shutdown, when a new lifetime registers, and by every sweep
        tick (:meth:`_recover_orphans`), never by ordinary requests.
        """
        for worker in tuple(self._retiring):
            try:
                await self._state.retire(worker)
            except _ConnectionLost as error:  # the handler reported the loss at CRITICAL already
                _LOGGER.error("retiring an ended DSP worker lifetime failed; it is retried later: %s", error)
                continue
            except Exception:
                _LOGGER.exception("retiring an ended DSP worker lifetime failed; it is retried later")
                continue
            self._retiring.discard(worker)

    async def _lifetime(self) -> None:
        """Register the current lifetime in the state handler, if it is not yet, before it creates any ownership.

        The first use after the serving loop ended starts a new lifetime
        first, and a lifetime about to register retires the ended ones first.
        In a forked child the first use starts the child's own lifetime.
        """
        scheduler = self._callback_scheduler
        if scheduler is not None and scheduler.loop.is_closed():
            self._scheduler()
        self._forked()
        if self._registered:
            return
        if self._retiring:
            await self._retire_ended()
        # Until the current lifetime is registered: one ended meanwhile is retired by a later call.
        while not self._registered:
            worker = self._worker
            await self._state.register(worker, os.getpid(), provider=self.config.service_id)
            self._registered = worker == self._worker

    def _mint(self, purpose: str) -> str:
        """Mint a token of the current lifetime, unique to this provider: ``worker:counter:purpose``.

        Only after :meth:`_lifetime`, with no suspension in between.
        """
        return f"{self._worker}:{next(self._tokens)}:{purpose}"

    async def _token(self, purpose: str) -> str:
        """Mint a reservation token of the registered current lifetime: ``worker:counter:purpose``."""
        await self._lifetime()
        return self._mint(purpose)

    async def _claim(self, action: str) -> str:
        """Mint a claim token for an automatic ``action``, as a reservation token, and hold it."""
        claim = await self._token(action)
        self._held_claims.add(claim)
        return claim

    async def _settle_claim(self, kind: ProcessKind, provider_pid: str, claim: str) -> None:
        """Give up a claim this worker holds: disown it in the state, if it is still there, and stop holding it."""
        try:
            await self._state.disown(kind, provider_pid, claim)
        finally:
            self._held_claims.discard(claim)

    async def _give_back(self, admission: _Admission | None, kind: ProcessKind, provider_pid: str) -> None:
        """Withdraw an admission :meth:`_schedule` did not take over, and settle the claim it carries."""
        if admission is None:
            return
        admission.withdraw()
        claim, admission.claim = admission.claim, None
        if claim is not None:
            await self._settle_claim(kind, provider_pid, claim)

    @property
    def authenticator(self) -> ConsumerAuthenticator | None:
        """Consumer authenticator fixed at construction; ``None`` for a catalogue-only provider."""
        return self._authenticator

    def _require_authenticator(self) -> None:
        """Refuse negotiation and transfer on a catalogue-only provider."""
        if self.authenticator is None:
            raise RuntimeError("negotiation and transfer require a provider created with an authenticator")

    def _agreement_timestamp(self) -> str:
        """Render the agreement timestamp, restating the DSP clock contract on failure."""
        try:
            return xsd_utc_timestamp(self._utc_clock())
        except TypeError as error:
            raise TypeError("utc_clock must return a datetime") from error
        except ValueError as error:
            raise ValueError("utc_clock must return a timezone-aware UTC datetime") from error

    def _publications(self) -> tuple[DspPublicationRecord, ...]:
        """Read the current publication source without taking ownership of it."""
        if self._inline_publications is not None:
            return self._inline_publications
        assert self._store is not None
        searcher = self._store.searcher()
        publication = searcher.variable(DspPublicationRecord)
        return tuple(
            DspPublicationRecord.from_obj(row.publication) for row in searcher.results(publication=publication)
        )

    @property
    def profile(self) -> CatalogueProfile:
        """Return a freshly validated catalogue snapshot."""
        return self.catalogue_policy.build_profile(
            self.config, self._publications(), dsp_conformant=self.authenticator is not None
        )

    def _dataset_maps(self) -> tuple[CatalogueProfile, dict[str, DatasetProfile], dict[str, DatasetProfile]]:
        profile = self.profile
        return (
            profile,
            {item.dataset.id: item for item in profile.datasets},
            {item.offer.id: item for item in profile.datasets},
        )

    def _served_datasets(self) -> tuple[dict[str, DatasetProfile], dict[str, DatasetProfile]]:
        """Index the datasets a process operation may refer to, by dataset and by offer identifier.

        A publication source without any dataset served through this provider
        (for example a live store after the last dataset was withdrawn, or
        whose remaining datasets are all held at other connectors) serves
        nothing, so the process operation answers its own DSP error. Any other
        source failure, including an invalid publication, propagates.
        """
        publications = self._publications()
        own = (None, self.config.service_id)
        if not any(item.dataset is not None and item.dataset.access_service_id in own for item in publications):
            return {}, {}
        profile = self.catalogue_policy.build_profile(
            self.config, publications, dsp_conformant=self.authenticator is not None
        )
        return (
            {item.dataset.id: item for item in profile.datasets},
            {item.offer.id: item for item in profile.datasets},
        )

    def automatic_batch(self) -> _AutomaticBatch:
        """Create a response-local holder for automatic callback actions.

        The HTTP adapter uses the returned private holder to release callbacks
        only from that response's background hook.  Ordinary callers do not
        need this seam: their automatic callbacks are scheduled immediately
        after the business method returns.

        :return: An empty response-local automatic callback holder.
        """
        return _AutomaticBatch()

    def has_automatic_actions(self, batch: _AutomaticBatch) -> bool:
        """Report whether a response-local holder has callbacks to release.

        :param batch: Holder returned by :meth:`automatic_batch`.
        :return: Whether the holder contains at least one action.
        """
        return bool(batch.deliveries)

    async def release_automatic(self, batch: _AutomaticBatch) -> None:
        """Schedule one response's automatic callbacks after its body was sent.

        :param batch: Holder returned by :meth:`automatic_batch`.
        """
        deliveries = tuple(batch.deliveries)
        batch.deliveries.clear()
        for scheduler, delivery in deliveries:
            scheduler.submit(delivery, admitted=True)
            scheduler.release_process(delivery.process)

    def _discard_automatic(self, batch: _AutomaticBatch) -> None:
        """Give back the admissions of a response's callbacks that will never be released.

        For a response that failed or was never sent; after
        :meth:`release_automatic` it does nothing. Each callback's claim is
        settled by a task of its scheduler's loop, since this is synchronous;
        :meth:`drain_automatic` waits for those tasks. A callback of a loop
        that has ended leaves its claim to recovery.
        """
        deliveries = tuple(batch.deliveries)
        batch.deliveries.clear()
        for scheduler, delivery in deliveries:
            scheduler.withdraw(delivery.party)
            scheduler.release_process(delivery.process)
        for scheduler, delivery in deliveries:
            scheduler.settle_unstarted(delivery)

    async def drain_automatic(self) -> None:
        """Wait until no automatic callback of the running event loop is queued, being delivered or being settled."""
        scheduler = self._current_scheduler()
        if scheduler is not None:
            await scheduler.drain()

    async def cancel_automatic(self) -> None:
        """Cancel and drain the automatic callbacks of the running event loop at shutdown.

        Queued callbacks are dropped and running ones cancelled; each releases
        its reservation as a failed delivery would, except that an expiry
        termination that never started is settled as a cancelled one, and
        gives up its claim.
        """
        scheduler = self._current_scheduler()
        if scheduler is not None:
            await scheduler.cancel()

    async def _shut_down(self) -> None:
        """End this worker's lifetime at the shutdown of the provider's last running application.

        The automatic callbacks of the running event loop are given up to
        ``shutdown_drain`` to be delivered, and within the same bound the
        voids due are written to the ``agreement_store``, before and after. Those left are then cancelled as by
        :meth:`cancel_automatic`, except that they settle nothing: each leaves
        its claim, and a reservation it made, as they are. The lifetime is
        then retired, also when this is cancelled (its callbacks are then
        cancelled at once), and retried by later sweeps while retirement
        fails: what it still owes is
        orphaned, and a later sweep of any provider sharing the state handler
        settles it, by its purpose, through
        :meth:`~httk.serve.dsp.state.DspStateHandler.recover`, and takes the
        automatic steps over. A manual operation still in flight when the
        lifetime retires is settled the same way.
        """
        scheduler = self._current_scheduler()

        async def write_voids() -> None:
            try:
                await self._write_voids()
            except _ConnectionLost as error:  # the handler reported the loss at CRITICAL already
                _LOGGER.error("writing the voids of terminated DSP agreements at shutdown failed: %s", error)
            except Exception:
                _LOGGER.exception("writing the voids of terminated DSP agreements at shutdown failed")

        async def drain() -> None:
            # Before the drain too, which one unreachable callback may use up.
            await write_voids()
            if scheduler is not None:
                await scheduler.drain()
            await write_voids()

        try:
            if self._shutdown_drain_seconds:
                with suppress(TimeoutError):
                    await asyncio.wait_for(drain(), self._shutdown_drain_seconds)
        finally:
            try:
                if scheduler is not None and await scheduler.cancel(shutdown=True):
                    _LOGGER.warning("automatic DSP callbacks not delivered at shutdown are left owed for recovery")
            finally:
                self._end_lifetime()
                await self._retire_ended()

    async def terminate_expired(self) -> int:
        """Start terminating, as the provider, the open processes of consumers that have expired.

        A consumer has expired once the provider's clock reaches its
        ``consumer_expires_at``. Each such process that is not terminal, has no
        reservation in flight and no claim of an automatic step, this
        provider's or another's, is terminated with code ``authorization-expired``:
        its termination is reserved, in one step for all the processes this run
        takes, so that the process can make no other transition (a request to
        it waits for the termination, as for any callback in flight, and is
        then refused), and then sent through the
        provider's callback scheduler, in the expired party's queue. These
        terminations are background deliveries: they never take the live
        pending-callback counts that admit consumers' requests, and they hold
        at most half of the ``callback_concurrency`` running slots (at least
        one). A run takes a process only while the background deliveries
        pending stay below ``pending_callbacks`` in total and below
        ``pending_callbacks_per_party`` for its party, transfers first; the
        others are left as they are and taken by a later run. When the callback
        fails, or is cancelled at shutdown (also while still queued), the
        process is terminated locally all the same and its delivery is recorded
        as out of sync, except at the worker's shutdown; so it is when :meth:`evict_records` abandons the
        termination of a process it keeps. When the callback sender repeatedly finds no capacity,
        the reservation is released instead, and a later run starts the
        termination again; so it is, through recovery, when the callback is
        cancelled at the worker's shutdown, which leaves the reservation as it
        is. A process skipped for a callback in flight is
        handled by a later run. Finalized negotiations are not touched. A
        termination the consumer was not told of is logged as a warning;
        :meth:`drain_automatic` waits for the started terminations.

        :return: Number of processes whose termination was started.
        :raises TypeError: If the provider's clock does not return an aware datetime.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        now = self._now()
        scheduler = self._scheduler()
        limits = self._limits
        async with scheduler.sweep_lock:
            prefix = await self._prefix()
            # What a cancelled call reserved unseen is left for this worker's own recovery,
            # which the sweep lock keeps out meanwhile.
            try:
                negotiations, transfers = await self._state.reserve_expired(
                    now,
                    token_prefix=prefix,
                    limit=limits["pending_callbacks"] - scheduler.background_total,
                    per_party_limit=limits["pending_callbacks_per_party"],
                    pending=scheduler.background_pending(),
                )
            except ValueError:
                if self._current_lifetime(prefix):
                    raise
                _LOGGER.debug("an expiry run of an ended DSP worker lifetime reserved nothing")
                return 0
            started = 0
            reservations: tuple[tuple[ProcessKind, NegotiationRecord | TransferRecord, str], ...] = (
                *(("transfer", transfer, token) for transfer, token in transfers),
                *(("negotiation", negotiation, token) for negotiation, token in negotiations),
            )
            # Each reservation not yet submitted or released is held until the run ends: one a run
            # ending early never reached is left to this worker's own recovery.
            remaining = {token for _kind, _record, token in reservations}
            self._held_tokens.update(remaining)
            try:
                for kind, record, token in reservations:
                    if not scheduler.admit(record.consumer, background=True):
                        try:
                            await self._release_reservation(kind, record.provider_pid, token)
                        finally:
                            self._held_tokens.discard(token)
                        _LOGGER.warning(
                            "expired DSP %s process found no background callback capacity; its termination was "
                            "released for a later run: providerPid=%r",
                            kind,
                            record.provider_pid,
                        )
                        continue
                    scheduler.submit(self._expiry_delivery(kind, record, token), admitted=True)
                    remaining.discard(token)
                    started += 1
            finally:
                self._held_tokens.difference_update(remaining)
            return started

    async def _prefix(self) -> str:
        """Mint a token prefix of the registered current lifetime: ``worker:counter:``."""
        await self._lifetime()
        return self._mint("")

    async def _recover_orphans(self) -> int:
        """Settle what lost workers, and this one's cancelled calls, left owed, and take over the automatic steps.

        Under the scheduler's sweep lock, so that no expiry run of this
        lifetime is reserving meanwhile, the state handler's
        :meth:`~httk.serve.dsp.state.DspStateHandler.recover` settles the
        orphaned reservations and hands this worker, within the background
        capacity left, as :meth:`terminate_expired` takes it, the claims of the
        automatic steps still owed. Each is held at once and queued as a
        background delivery of the step its action names; one that cannot be
        built is logged and disowned.

        :return: Number of automatic steps taken over.
        """
        scheduler = self._scheduler()
        limits = self._limits
        async with scheduler.sweep_lock:
            prefix = await self._prefix()
            if self._retiring:
                # Each sweep tick retries the retirements that failed, so that what they owe is recovered.
                await self._retire_ended()
            try:
                recovered = await self._state.recover(
                    self._worker,
                    held_tokens=frozenset(self._held_tokens),
                    held_claims=frozenset(self._held_claims),
                    claim_prefix=f"{prefix}recover:",
                    limit=limits["pending_callbacks"] - scheduler.background_total,
                    per_party_limit=limits["pending_callbacks_per_party"],
                    pending=scheduler.background_pending(),
                )
            except ValueError:
                if self._current_lifetime(prefix):
                    raise
                _LOGGER.debug("a recovery by an ended DSP worker lifetime took nothing")
                return 0
            owed = [(record, record.claim) for record in recovered if record.claim is not None]
            self._held_claims.update(claim for _record, claim in owed)
            failed: list[tuple[ProcessKind, str, str]] = []
            for record, claim in owed:
                kind: ProcessKind = "negotiation" if isinstance(record, NegotiationRecord) else "transfer"
                try:
                    step = self._owed_step(kind, record.provider_pid, claim.rpartition(":")[2])
                    delivery = self._claimed_delivery(
                        record.consumer,
                        kind,
                        record.provider_pid,
                        record.callback_address,
                        claim,
                        step,
                        background=True,
                    )
                except Exception:
                    _LOGGER.exception("a recovered automatic DSP step could not be scheduled")
                    failed.append((kind, record.provider_pid, claim))
                    continue
                scheduler.submit(delivery, admitted=False)
            try:
                for kind, provider_pid, claim in failed:
                    await self._settle_claim(kind, provider_pid, claim)
            finally:
                # One whose settlement was cancelled is recovered again as this worker's own orphan.
                self._held_claims.difference_update(claim for _kind, _pid, claim in failed)
            return len(owed)

    def _owed_step(self, kind: ProcessKind, provider_pid: str, action: str) -> _ClaimedCallback:
        """Return the automatic step a claim's ``action`` owes a process; a ``KeyError`` for an action owing none."""
        if action == "termination":
            return self._claimed_termination(kind, provider_pid, _LOST_REASON)
        steps: dict[str, _ClaimedCallback]
        if kind == "negotiation":
            steps = {
                "agreement": lambda claim: self._send_agreement(provider_pid, claim),
                "finalized": lambda claim: self._finalize_negotiation(provider_pid, claim),
            }
        else:
            steps = {
                "start": lambda claim: self._start_transfer(provider_pid, claim=claim),
                "repeat-start": lambda claim: self._repeat_start(provider_pid, claim),
            }
        return steps[action]

    def _expiry_delivery(self, kind: ProcessKind, record: NegotiationRecord | TransferRecord, token: str) -> Delivery:
        """Build the scheduled termination of an expired consumer's process whose termination is reserved.

        The delivery holds ``token`` until it settles the reservation.
        """
        provider_pid = record.provider_pid
        if isinstance(record, NegotiationRecord):
            negotiation = (record, token)

            def termination() -> Awaitable[None]:
                return self._terminate_negotiation(
                    provider_pid, code=_EXPIRED_CODE, reason=_EXPIRED_REASON, abandon=True, reserved=negotiation
                )

        else:
            transfer = (record, token)

            def termination() -> Awaitable[None]:
                return self._terminate_transfer(
                    provider_pid, code=_EXPIRED_CODE, reason=_EXPIRED_REASON, abandon=True, reserved=transfer
                )

        async def run() -> None:
            settled = True
            try:
                await self._run_automatic(self._terminate_expired_process(kind, provider_pid, termination()))
            except DeferredDelivery:
                settled = False  # queued again, still holding its reservation
                raise
            finally:
                if settled:
                    self._held_tokens.discard(token)

        async def exhausted(deferred: DeferredDelivery) -> None:
            try:
                await self._release_reservation(kind, provider_pid, token)
            finally:
                self._held_tokens.discard(token)
            self._log_undelivered(deferred)

        async def cancelled() -> None:
            if delivery.shutdown:
                self._held_tokens.discard(token)  # left reserved, for recovery to release
                return
            fail = self._state.fail_negotiation if kind == "negotiation" else self._state.fail_transfer
            try:
                await fail(
                    provider_pid,
                    token,
                    detail="callback delivery was cancelled",
                    retries=0,
                    state="TERMINATED",
                    now=self._settled_at(kind, "TERMINATED"),
                )
            finally:
                self._held_tokens.discard(token)

        delivery = Delivery(
            party=record.consumer,
            process=(kind, provider_pid),
            host=_callback_host(record.callback_address),
            run=run,
            exhausted=exhausted,
            cancelled=cancelled,
            background=True,
        )
        return delivery

    async def _terminate_expired_process(
        self, kind: ProcessKind, provider_pid: str, termination: Awaitable[None]
    ) -> None:
        """Await one expired consumer's process termination, logging an undelivered one as a warning."""
        try:
            await termination
        except DeferredDelivery:
            raise
        except DspProtocolError as error:
            if error.code != "callback-failed":
                raise
            _LOGGER.warning(
                "expired DSP %s process was terminated for expiry but the consumer was not notified "
                "(out of sync): providerPid=%r",
                kind,
                provider_pid,
            )

    async def evict_records(self) -> int:
        """Evict the process records that the retention limits no longer keep.

        In order, by the provider's clock (``now``) and its
        :attr:`limits`:

        - every process, in any state, of a consumer that expired at least
          ``expired_party_grace_seconds`` ago, with its agreement and data
          credentials; its queued automatic callbacks are dropped and its
          running ones cancelled first, and the processes are found and evicted
          in one step, so that none gets a new callback in between. A process
          whose only callback is still held for the response that admitted it
          is kept, and evicted by a later run once the callback was released
          and abandoned, or given back. So is a process with a reservation in
          flight, or with another provider's claim on an automatic step,
          until that is settled. An abandoned expiry termination settles its
          process ``TERMINATED``, with its delivery recorded as out of sync;
        - a ``TERMINATED`` negotiation, and a ``COMPLETED`` or ``TERMINATED``
          transfer, terminal for at least ``terminal_retention_seconds``;
        - a ``FINALIZED`` negotiation and its agreement once its consumer has
          expired, or, for a consumer that never expires, finalized for at
          least ``agreement_retention_seconds``.

        The last two never evict a process with a callback reserved, queued or
        running, nor a negotiation whose agreement a transfer that is not
        terminal still uses, nor one whose agreement's void is due in the
        ``agreement_store``. A terminal process whose terminal time could not
        be read (the clock failed when it settled) is given ``now`` as its
        terminal time, and retained from then. An evicted process, its
        agreement and its data credentials are unknown afterwards, except an
        agreement kept in the ``agreement_store``, which the store keeps valid
        or void, beyond ``agreement_retention_seconds``; so is the
        consumer process identifier of an evicted transfer, so that a repeated
        request for it is a new request. Before its grace period ends, the
        processes of an expired consumer that are not terminal are kept, so
        their expiry terminations can run.

        :return: Number of processes evicted.
        :raises TypeError: If the provider's clock does not return an aware datetime.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        now = self._now()
        limits = self._limits
        cutoff = now - timedelta(seconds=limits["expired_party_grace_seconds"])
        scheduler = self._current_scheduler()
        if scheduler is not None:
            # A process keeps the claim of a discarded callback until its settlement has run.
            await scheduler.wait_settled()

        def busy() -> frozenset[tuple[ProcessKind, str]]:
            return frozenset() if scheduler is None else scheduler.processes()

        evicted, kept = await self._state.evict_expired(cutoff, keep=busy())
        while kept:
            assert scheduler is not None
            # A process busy only with a delivery held for its response has nothing to
            # abandon; it is kept for a later run, since looping would never let the
            # response's hook release it.
            if not await scheduler.abandon(kept):
                break
            removed, kept = await self._state.evict_expired(cutoff, keep=busy())
            evicted += removed
        evicted += await self._state.evict_retained(
            now,
            terminal_retention=timedelta(seconds=limits["terminal_retention_seconds"]),
            agreement_retention=timedelta(seconds=limits["agreement_retention_seconds"]),
            keep=busy(),
        )
        return evicted

    async def sweep_expired(self) -> None:
        """Run :meth:`evict_records` and :meth:`terminate_expired` once every sweep interval until cancelled.

        Each run first settles what lost provider workers sharing the state
        handler left owed, taking over the automatic steps they owed, so that
        eviction then finds their processes settled. It then writes to the
        ``agreement_store`` the voids of the agreements whose negotiations
        were terminated, so that eviction may remove those negotiations. A
        failing run of any step is logged and the next run still takes place.

        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        steps: tuple[tuple[Callable[[], Awaitable[int]], str], ...] = (
            (self._recover_orphans, "recovering the automatic DSP steps of lost workers failed"),
            (self._write_voids, "writing the voids of terminated DSP agreements failed"),
            (self.evict_records, "evicting retained DSP process records failed"),
            (self.terminate_expired, "terminating the processes of expired consumers failed"),
        )
        while True:
            await asyncio.sleep(self._expiry_sweep_seconds)
            for step, failure in steps:
                try:
                    await step()
                except _ConnectionLost as error:
                    _LOGGER.error("%s: %s", failure, error)  # the handler reported the loss at CRITICAL already
                except Exception:
                    _LOGGER.exception(failure)

    def version_document(self) -> dict[str, JsonValue]:
        """Return the DSP 2025-1 HTTPS version-discovery document.

        With an authenticator, the entry carries its ``auth`` object.

        :return: Plain DSP protocol-version document.
        """
        document = version_document(self.config.service_id)
        if self.authenticator is not None:
            versions = document["protocolVersions"]
            assert isinstance(versions, list)
            entry = versions[0]
            assert isinstance(entry, dict)
            entry["auth"] = dict(self.authenticator.auth)
        return document

    def dsp_catalogue(self, request: dict[str, object]) -> dict[str, JsonValue]:
        """Return the complete, unpaginated DSP catalogue snapshot for an empty catalogue filter.

        :param request: Catalog request message JSON.
        :return: Plain DSP catalogue document.
        :raises httk.serve.dsp.models.DspProtocolError: If the request is malformed or filters are unsupported.
        """
        self.validate_catalogue_request(request)
        return self.catalogue_policy.serialize_catalogue(self.profile, alternate=False)

    def catalogue(
        self,
        request: dict[str, object],
        representation: DspCatalogueRepresentation,
        *,
        page: str | None = None,
        snapshot: str | None = None,
    ) -> tuple[dict[str, JsonValue], dict[str, str]]:
        """Return one page of the current catalogue snapshot, in a representation selected by the policy.

        The snapshot fingerprint is :func:`catalogue_fingerprint` of the
        complete DSP projection, so every representation of one snapshot shares
        it. Without ``page`` and ``snapshot`` the first page of the current
        snapshot is returned. A page reference names a page number and the
        snapshot fingerprint, and is honoured only while the snapshot is
        unchanged. Pages hold
        :attr:`~httk.serve.dsp.config.DspProviderConfig.page_size` datasets;
        only the top-level ``dataset`` array differs between them. The headers
        are the representation's, plus a weak ``ETag`` carrying the
        fingerprint and a ``Link`` field (RFC 8288) with absolute ``next`` and
        ``previous`` page references below
        :attr:`~httk.serve.dsp.config.DspProviderConfig.service_endpoint_url`,
        ahead of any ``Link`` of the representation.

        :param request: Catalog request message JSON.
        :param representation: Value returned by :meth:`select_catalogue_representation`.
        :param page: Page number from a page reference, if any.
        :param snapshot: Snapshot fingerprint from a page reference, if any.
        :return: The page document and its response headers.
        :raises httk.serve.dsp.models.DspProtocolError: If the request is
            malformed, its filter is unsupported, or the page reference is
            malformed, out of range or of another snapshot (``404 not-found``).
        :raises TypeError: If paging is configured and the policy's document has
            no top-level ``dataset`` array.
        """
        self.validate_catalogue_request(request)
        # Limitation: every page rebuilds and hashes the complete snapshot (O(N) per page);
        # caching by fingerprint, or paging from a store cursor, would serve large catalogues better.
        profile = self.profile
        dsp_document = self.catalogue_policy.serialize_catalogue(profile, alternate=False)
        fingerprint = catalogue_fingerprint(dsp_document)
        document = (
            self.catalogue_policy.serialize_catalogue(profile, alternate=True)
            if representation.alternate
            else dsp_document
        )
        datasets = document.get("dataset")
        if not isinstance(datasets, list):
            if self.config.page_size is not None:
                raise TypeError("a paged catalogue document must have a top-level dataset array")
            datasets = []
        size = self.config.page_size or max(len(datasets), 1)
        if page is None and snapshot is None:
            number = 0
        elif (
            page is None
            or snapshot != fingerprint
            or _PAGE_NUMBER.fullmatch(page) is None
            or int(page) * size >= len(datasets)
        ):
            raise DspProtocolError("catalog", 404, "catalogue page reference is unknown or expired", code="not-found")
        else:
            number = int(page)
        links: list[str] = []
        if self.config.page_size is not None:
            document["dataset"] = datasets[number * size : (number + 1) * size]
            url = f"{self.config.service_endpoint_url}/catalog/request"
            if (number + 1) * size < len(datasets):
                links.append(f'<{url}?page={number + 1}&snapshot={fingerprint}>; rel="next"')
            if number > 0:
                links.append(f'<{url}?page={number - 1}&snapshot={fingerprint}>; rel="previous"')
        headers = dict(representation.headers)
        headers["ETag"] = f'W/"{fingerprint}"'
        if "Link" in headers:
            links.append(headers["Link"])
        if links:
            headers["Link"] = ", ".join(links)
        return document, headers

    def select_catalogue_representation(self, accept: str | None) -> DspCatalogueRepresentation:
        """Select a catalogue response representation through the active policy.

        :param accept: Raw HTTP ``Accept`` field, or ``None`` when absent.
        :return: Selected representation metadata.
        """
        return self.catalogue_policy.select_catalogue_representation(self.config, accept)

    def validate_catalogue_request(self, request: dict[str, object]) -> None:
        """Validate the one unfiltered catalogue request supported by DSP minimal."""
        message = _message_object(request, "catalog")
        _validate_common_message(message, "CatalogRequestMessage", "catalog")
        self.catalogue_policy.validate_catalogue_request(self.config, message)

    def dsp_dataset(self, dataset_id: str) -> dict[str, JsonValue]:
        """Return one DSP dataset only when its ID exactly matches.

        :param dataset_id: Requested dataset identifier.
        :return: Plain DSP dataset document.
        :raises httk.serve.dsp.models.DspProtocolError: If the identifier is absent or unknown.
        """
        _profile, datasets_by_id, _datasets_by_offer = self._dataset_maps()
        if not isinstance(dataset_id, str) or dataset_id not in datasets_by_id:
            raise DspProtocolError("catalog", 404, "dataset was not found", code="not-found")
        return self.catalogue_policy.serialize_dataset(datasets_by_id[dataset_id])

    def dcat_catalogue(self) -> dict[str, JsonValue]:
        """Return the separate strict owned-context DCAT-AP projection.

        :return: Plain DCAT-AP-compatible JSON-LD catalogue document.
        """
        return self.catalogue_policy.serialize_catalogue(self.profile, alternate=True)

    async def authorize_data_access(self, credential: str, dataset_id: str | None) -> DatasetProfile | None:
        """Return the protected dataset a data credential currently grants, if it is ``dataset_id``.

        The credential is the one most recently sent in a start of a transfer of
        a protected dataset (see :meth:`start_transfer`); it is looked up by its
        SHA-256 digest, compared in constant time. It is accepted only while all
        of these hold:

        - the transfer is ``STARTED``, or the start carrying it is still being
          delivered; while a repeated start is being delivered, both the
          previous credential and the new one are accepted;
        - no other provider callback (a suspension, completion or termination)
          is being delivered;
        - the transfer is not out of sync after an undelivered callback;
        - the consumer's authentication has not expired by the provider's clock
          (the clock is before ``consumer_expires_at``);
        - the transfer's agreement is valid (its finalization was attempted and
          its negotiation is not terminated) and its target is ``dataset_id``;
        - that dataset is still served here, in the transfer's format, and still
          protected (without a download URL).

        Nothing is revoked explicitly: suspension, completion and termination
        (a provider's from the moment it is initiated), expiry, an undelivered
        callback, an acknowledged newer start and a change of the publication
        end the access as they happen, and a consumer resume after a suspension
        restores it.

        :param credential: Credential as presented.
        :param dataset_id: Dataset the request addresses, or ``None`` for an
            unknown resource, which is never granted.
        :return: The live dataset profile, or ``None`` when the credential grants nothing here.
        :raises TypeError: If the provider's clock does not return an aware datetime.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        digest = hashlib.sha256(credential.encode("utf-8", "surrogatepass")).hexdigest()
        found = await self._state.data_credential_transfer(digest)
        now = self._utc_clock()
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise TypeError("utc_clock must return an aware datetime")
        if found is None or dataset_id is None:
            return None
        transfer, pending = found
        starting = (
            transfer.pending_transition is not None
            and transfer.pending_transition == transfer.data_credential_reservation
        )
        if transfer.pending_transition is not None and not starting:
            return None
        if (transfer.state != "STARTED" and not pending) or transfer.delivery.out_of_sync:
            return None
        if transfer.consumer_expires_at is not None and not now < transfer.consumer_expires_at:
            return None
        agreement = await self._agreement(transfer.consumer, transfer.agreement_id, transfer.consumer_expires_at)
        if agreement is None or not agreement[1] or agreement[0].target != dataset_id:
            return None
        publication = self._served_dataset(dataset_id)
        if (
            publication is None
            or publication.distribution.format != transfer.format
            or publication.distribution.download_url is not None
        ):
            return None
        return publication

    async def owns(self, kind: ProcessKind, provider_pid: str, consumer: str) -> bool:
        """Report whether a party owns one negotiation or transfer process.

        :param kind: Process area of ``provider_pid``.
        :param provider_pid: Provider process identifier.
        :param consumer: Authenticated party identifier.
        :return: Whether the process exists and was created by ``consumer``.
        :raises RuntimeError: If the provider has no authenticator.
        """
        return await self._owned_pids(kind, provider_pid, consumer) is not None

    async def _owned_pids(self, kind: ProcessKind, provider_pid: str, consumer: str) -> tuple[str, str] | None:
        """Return the stored ``providerPid`` and ``consumerPid`` of a process ``consumer`` owns, if it does.

        :param kind: Process area of ``provider_pid``.
        :param provider_pid: Provider process identifier.
        :param consumer: Authenticated party identifier.
        :return: The process's stored identifiers, or ``None`` when it does not
            exist or belongs to another party.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        try:
            if kind == "negotiation":
                record: NegotiationRecord | TransferRecord = await self._state.negotiation(provider_pid)
            else:
                record = await self._state.transfer(provider_pid)
        except KeyError:
            return None
        if record.consumer != consumer:
            return None
        return record.provider_pid, record.consumer_pid

    async def get_negotiation(self, provider_pid: str, *, consumer: str) -> dict[str, JsonValue]:
        """Return one acknowledged negotiation process.

        :param provider_pid: Provider negotiation process identifier.
        :param consumer: Authenticated party identifier.
        :return: Plain DSP negotiation document.
        :raises httk.serve.dsp.models.DspProtocolError: If the party owns no such process.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        return serialize_negotiation(await self._owned_negotiation(provider_pid, consumer))

    async def request_negotiation(
        self,
        message: dict[str, object],
        *,
        consumer: str,
        consumer_expires_at: datetime | None = None,
        _automatic_batch: _AutomaticBatch | None = None,
    ) -> dict[str, JsonValue]:
        """Accept an initial consumer contract request.

        The initial request must omit ``providerPid``, identify the configured
        offer and dataset exactly, and provide an HTTPS callback. The new process
        belongs to ``consumer``, which becomes the ``assignee`` of its agreement.
        With automatic progression enabled, the agreement callback is scheduled
        only after the returned process snapshot has been acknowledged to the
        caller.

        A valid request is refused with ``429``, storing nothing, when the
        party already holds ``processes_per_party`` processes or the provider
        ``processes`` (code ``too-many-processes``), or, with automatic
        progression, when the agreement callback cannot be admitted because
        the party already has ``pending_callbacks_per_party`` callbacks pending
        or the provider ``pending_callbacks`` (code ``too-many-callbacks``).

        :param message: Contract request message JSON.
        :param consumer: Authenticated party identifier.
        :param consumer_expires_at: Aware time from which ``consumer`` can no
            longer authenticate, or ``None`` if it never expires.
        :param _automatic_batch: Optional response-local holder used by the HTTP adapter.
        :return: Newly created DSP negotiation document.
        :raises httk.serve.dsp.models.DspProtocolError: If message validation
            fails, or a limit refuses the request.
        :raises TypeError: If ``consumer`` or ``consumer_expires_at`` is malformed.
        :raises RuntimeError: If the provider has no authenticator, or
            ``uuid_factory`` yields an unusable process identifier.
        """
        self._require_authenticator()
        consumer = _party(consumer)
        consumer_expires_at = _expiry(consumer_expires_at)
        request = _message_object(message, "negotiation")
        _validate_common_message(request, "ContractRequestMessage", "negotiation")
        if "providerPid" in request:
            raise DspProtocolError("negotiation", 400, "initial requests must omit providerPid", code="invalid-pid")
        consumer_pid = self._identifier(request, "consumerPid", "negotiation")
        callback = self._callback_address(request.get("callbackAddress"), "negotiation")
        policy = self._validate_offer(request.get("offer"), "negotiation")
        record = NegotiationRecord(
            provider_pid=self._new_provider_pid(),
            consumer_pid=consumer_pid,
            callback_address=callback,
            state="REQUESTED",
            policy=policy,
            consumer=consumer,
            consumer_expires_at=consumer_expires_at,
        )
        admission = self._admission("negotiation", consumer)
        try:
            if admission is not None:
                admission.take()
                admission.claim = await self._claim("agreement")
            try:
                stored = await self._state.create_negotiation(
                    record,
                    processes_per_party=self._limits["processes_per_party"],
                    processes=self._limits["processes"],
                    claim=None if admission is None else admission.claim,
                )
            except ValueError as error:
                refusal = self._lifetime_ended("negotiation", None if admission is None else admission.claim)
                raise refusal or DspProtocolError(
                    "negotiation", 400, "the process identifier is already in use", code="duplicate-process"
                ) from error
            except ProcessLimitReached as error:
                raise self._too_many_processes("negotiation") from error
            if admission is not None and stored.claim == admission.claim:
                self._schedule(
                    _automatic_batch,
                    admission,
                    "negotiation",
                    record.provider_pid,
                    record.callback_address,
                    lambda claim: self._send_agreement(record.provider_pid, claim),
                )
        finally:
            # Gives the admission and its claim back on every exit before _schedule took them over.
            await self._give_back(admission, "negotiation", record.provider_pid)
        return serialize_negotiation(record)

    async def counter_request(self, provider_pid: str, message: dict[str, object], *, consumer: str) -> None:
        """Receive a consumer counter-request after a provider offer.

        :param provider_pid: Provider negotiation process identifier from the route.
        :param message: Consumer contract request message JSON.
        :param consumer: Authenticated party identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If the party owns no such
            process, or PIDs, policy, or the transition are invalid, or a callback
            of the process stays in flight.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        record = await self._owned_negotiation(provider_pid, consumer)
        request = _message_object(message, "negotiation")
        _validate_common_message(request, "ContractRequestMessage", "negotiation")
        self._assert_process_pids(record.provider_pid, record.consumer_pid, provider_pid, request, "negotiation")
        policy = self._validate_offer(request.get("offer"), "negotiation")
        if policy != record.policy:
            raise DspProtocolError(
                "negotiation",
                400,
                "counter-request offer must match the negotiation's selected offer",
                code="invalid-offer",
            )
        await self._receive_negotiation(record, frozenset({"OFFERED"}), "REQUESTED")

    async def negotiation_event(self, provider_pid: str, message: dict[str, object], *, consumer: str) -> None:
        """Receive the only permitted consumer negotiation event, ``ACCEPTED``.

        :param provider_pid: Provider negotiation process identifier from the route.
        :param message: Contract-negotiation event message JSON.
        :param consumer: Authenticated party identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If the party owns no such
            process, or PIDs, event, or transition are invalid, or a callback of
            the process stays in flight.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        record = await self._owned_negotiation(provider_pid, consumer)
        event = _message_object(message, "negotiation")
        _validate_common_message(event, "ContractNegotiationEventMessage", "negotiation")
        self._assert_process_pids(record.provider_pid, record.consumer_pid, provider_pid, event, "negotiation")
        if event.get("eventType") != "ACCEPTED":
            raise DspProtocolError(
                "negotiation", 400, "only consumer ACCEPTED events are accepted", code="invalid-event"
            )
        await self._receive_negotiation(record, frozenset({"OFFERED"}), "ACCEPTED")

    async def verify_agreement(
        self,
        provider_pid: str,
        message: dict[str, object],
        *,
        consumer: str,
        _automatic_batch: _AutomaticBatch | None = None,
    ) -> None:
        """Receive consumer verification of an acknowledged agreement.

        Once the transition from ``AGREED`` is known to be valid, the agreement
        is validated before the process moves to ``VERIFIED``: its target
        must be a dataset that the live catalogue still offers (its
        ``assignee`` is ``consumer``, the process owner, by construction).
        Otherwise the process is left unchanged, no finalization is scheduled
        and the error is ``invalid-agreement``. With automatic
        progression, a verification whose finalization callback cannot be
        admitted (see :meth:`request_negotiation`) is refused with ``429
        too-many-callbacks`` and leaves the process unchanged.

        :param provider_pid: Provider negotiation process identifier from the route.
        :param message: Agreement-verification message JSON.
        :param consumer: Authenticated party identifier.
        :param _automatic_batch: Optional response-local holder used by the HTTP adapter.
        :raises httk.serve.dsp.models.DspProtocolError: If the party owns no such
            process, or PIDs, state, the agreement, or finalization delivery are
            invalid, or a callback of the process stays in flight.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        record = await self._owned_negotiation(provider_pid, consumer)
        verification = _message_object(message, "negotiation")
        _validate_common_message(verification, "ContractAgreementVerificationMessage", "negotiation")
        self._assert_process_pids(record.provider_pid, record.consumer_pid, provider_pid, verification, "negotiation")
        expected = frozenset({"AGREED"})
        # The transition is validated first, so that a wrong-state verification is an
        # invalid transition whatever the catalogue holds; the atomic receive below
        # validates it again. ``record`` is fresh: nothing was awaited since it was read.
        record = await self._admitting("negotiation", record, expected)
        # Only AGREED is accepted, which always carries the agreement this party
        # negotiated, and keeps it; the ``None`` test only narrows the type.
        agreement = record.agreement
        if agreement is None or self._served_dataset(agreement.target) is None:
            raise DspProtocolError(
                "negotiation",
                400,
                "the agreement cannot be validated",
                code="invalid-agreement",
                provider_pid=record.provider_pid,
                consumer_pid=record.consumer_pid,
            )
        admission = self._admission("negotiation", consumer)
        try:
            if admission is not None:
                admission.take(record.provider_pid, record.consumer_pid)
                admission.claim = await self._claim("finalized")
            verified = await self._receive_negotiation(
                record, expected, "VERIFIED", claim=None if admission is None else admission.claim
            )
            if admission is not None and verified.claim == admission.claim:
                self._schedule(
                    _automatic_batch,
                    admission,
                    "negotiation",
                    provider_pid,
                    record.callback_address,
                    lambda claim: self._finalize_negotiation(provider_pid, claim),
                )
        finally:
            await self._give_back(admission, "negotiation", provider_pid)

    async def receive_negotiation_termination(
        self, provider_pid: str, message: dict[str, object], *, consumer: str
    ) -> None:
        """Receive consumer termination of a nonterminal negotiation.

        :param provider_pid: Provider negotiation process identifier from the route.
        :param message: Negotiation-termination message JSON.
        :param consumer: Authenticated party identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If the party owns no such
            process, or PIDs or the transition are invalid, or a callback of the
            process stays in flight.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        record = await self._owned_negotiation(provider_pid, consumer)
        termination = _message_object(message, "negotiation")
        _validate_common_message(termination, "ContractNegotiationTerminationMessage", "negotiation")
        self._assert_process_pids(record.provider_pid, record.consumer_pid, provider_pid, termination, "negotiation")
        await self._receive_negotiation(
            record, frozenset({"REQUESTED", "OFFERED", "ACCEPTED", "AGREED", "VERIFIED"}), "TERMINATED"
        )

    async def get_transfer(self, provider_pid: str, *, consumer: str) -> dict[str, JsonValue]:
        """Return one acknowledged transfer process.

        :param provider_pid: Provider transfer-process identifier.
        :param consumer: Authenticated party identifier.
        :return: Plain DSP transfer-process document.
        :raises httk.serve.dsp.models.DspProtocolError: If the party owns no such process.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        return serialize_transfer(await self._owned_transfer(provider_pid, consumer))

    async def request_transfer(
        self,
        message: dict[str, object],
        *,
        consumer: str,
        consumer_expires_at: datetime | None = None,
        _automatic_batch: _AutomaticBatch | None = None,
    ) -> dict[str, JsonValue]:
        """Accept a consumer pull transfer request under a finalized agreement.

        Only the party that negotiated the agreement may request a transfer
        under it; for any other party the agreement does not exist. The
        agreement is resolved right after the message's type is checked, before
        any other check. Identical repeated requests by the same party with the
        same consumer process ID return the original transfer even if the
        catalogue has changed since; a reuse with a different agreement,
        callback, or format is rejected as ``duplicate-process``. Only a new
        transfer is checked against the live catalogue: the agreement must be
        valid (its finalization was attempted and its negotiation is not
        terminated; see ``agreement_store``) and its target a catalogue
        dataset offered in the requested format. Other parties' consumer
        process IDs are never considered. When the agreement store cannot be
        read, the request is refused with the retryable ``429
        service-unavailable``.

        With automatic progression, an identical repeated request also gets the
        provider's start, which the consumer may have lost: a transfer still
        ``REQUESTED`` is started, and a ``STARTED`` one gets its start message
        again, built as by :meth:`start_transfer` (DSP 2025-1 transfer request
        idempotency); for a protected dataset it carries a new data credential,
        which replaces the previous one once the consumer acknowledges it. That
        repeated start is not a transition: a consumer that refuses it or
        cannot be reached leaves the transfer ``STARTED``, in sync and with its
        previous credential, and the failure is only logged at ``INFO``. A repeated request for a transfer that
        is out of sync, ``SUSPENDED``, ``COMPLETED`` or ``TERMINATED``, or
        whose start or repeated start is still owed (queued or being sent, by
        any provider sharing the state handler), or that has another callback
        in flight, is only answered with the transfer's current state, and
        nothing more is sent.
        A transfer that has been evicted is unknown, together with its
        consumer process ID: a repeated request for it creates a new transfer.

        A request for a new transfer is refused with ``429``, storing nothing,
        when the party already holds ``processes_per_party`` processes or the
        provider ``processes`` (code ``too-many-processes``); an identical
        repeated request is never refused for that. With automatic progression,
        any request whose start, or repeated start, cannot be admitted to the
        callback scheduler (see :meth:`request_negotiation`) is refused with
        ``429 too-many-callbacks``: a new transfer is then not stored, and a
        repeated request changes nothing and sends nothing, exactly as if the
        repeated start had not been due.

        :param message: Transfer request message JSON.
        :param consumer: Authenticated party identifier.
        :param consumer_expires_at: Aware time from which ``consumer`` can no
            longer authenticate, or ``None`` if it never expires; recorded on a
            new transfer only.
        :param _automatic_batch: Optional response-local holder used by the HTTP adapter.
        :return: Newly created or idempotently recovered transfer-process document.
        :raises httk.serve.dsp.models.DspProtocolError: If the party has no such
            agreement, request validation fails, or a limit refuses the request.
        :raises TypeError: If ``consumer`` or ``consumer_expires_at`` is malformed.
        :raises RuntimeError: If the provider has no authenticator, or
            ``uuid_factory`` yields an unusable process identifier.
        """
        self._require_authenticator()
        consumer = _party(consumer)
        consumer_expires_at = _expiry(consumer_expires_at)
        request = _message_object(message, "transfer")
        _validate_common_message(request, "TransferRequestMessage", "transfer")
        agreement_id = self._identifier(request, "agreementId", "transfer")
        found = await self._agreement(consumer, agreement_id, consumer_expires_at, unavailable=self._store_refusal)
        if found is None:
            raise process_not_found("transfer")
        agreement, valid = found
        consumer_pid = self._identifier(request, "consumerPid", "transfer")
        callback = self._callback_address(request.get("callbackAddress"), "transfer")
        if "dataAddress" in request:
            raise DspProtocolError(
                "transfer", 400, "consumer dataAddress is not accepted for HttpData-PULL", code="invalid-data-address"
            )
        requested_format = request.get("format")
        stored = await self._state.transfer_for_consumer(consumer, consumer_pid)
        if stored is None:
            publication = self._served_dataset(agreement.target)
            if not valid or publication is None:
                raise DspProtocolError(
                    "transfer",
                    400,
                    "a finalized agreement for a catalogue dataset is required",
                    code="invalid-agreement",
                )
            transfer_format = publication.distribution.format
            if requested_format != transfer_format:
                raise DspProtocolError("transfer", 400, "transfer format is not supported", code="unsupported-format")
            # A candidate that turns out to be a repetition leaves its provider process identifier unused.
            candidate = TransferRecord(
                provider_pid=self._new_provider_pid(),
                consumer_pid=consumer_pid,
                callback_address=callback,
                agreement_id=agreement_id,
                format=transfer_format,
                state="REQUESTED",
                consumer=consumer,
                consumer_expires_at=consumer_expires_at,
            )
            admission = self._admission("transfer", consumer)
            try:
                if admission is not None:
                    admission.take()
                    admission.claim = await self._claim("start")
                try:
                    stored, created = await self._state.get_or_create_transfer_for_consumer(
                        candidate,
                        processes_per_party=self._limits["processes_per_party"],
                        processes=self._limits["processes"],
                        claim=None if admission is None else admission.claim,
                    )
                except ValueError as error:
                    refusal = self._lifetime_ended("transfer", None if admission is None else admission.claim)
                    raise refusal or DspProtocolError(
                        "transfer", 400, "the process identifier is already in use", code="duplicate-process"
                    ) from error
                except ProcessLimitReached as error:
                    raise self._too_many_processes("transfer") from error
                if created and admission is not None and stored.claim == admission.claim:
                    new = stored.provider_pid
                    self._schedule(
                        _automatic_batch,
                        admission,
                        "transfer",
                        new,
                        stored.callback_address,
                        lambda claim: self._start_transfer(new, claim=claim),
                    )
            finally:
                # An existing transfer found meanwhile is answered below, as a repeated request.
                await self._give_back(admission, "transfer", candidate.provider_pid)
            if created:
                return serialize_transfer(stored)
        if (
            stored.callback_address != callback
            or stored.agreement_id != agreement_id
            or stored.format != requested_format
        ):
            raise DspProtocolError(
                "transfer", 400, "consumerPid is already used by a conflicting transfer", code="duplicate-process"
            )
        admission = self._admission("transfer", consumer)
        # The snapshot only spares an admission when nothing can be owed; the claim decides.
        if (
            admission is not None
            and not stored.delivery.out_of_sync
            and stored.state in {"REQUESTED", "STARTED"}
            and stored.pending_transition is None
            and stored.claim is None
        ):
            provider_pid = stored.provider_pid
            try:
                admission.take()
                replay = await self._claim_replay(provider_pid)
                if replay is not None:
                    admission.claim, repeat = replay
                    self._schedule(
                        _automatic_batch,
                        admission,
                        "transfer",
                        provider_pid,
                        stored.callback_address,
                        lambda claim: (
                            self._repeat_start(provider_pid, claim)
                            if repeat
                            else self._start_transfer(provider_pid, claim=claim)
                        ),
                    )
            finally:
                await self._give_back(admission, "transfer", provider_pid)
        return serialize_transfer(stored)

    async def _claim_replay(self, provider_pid: str) -> tuple[str, bool] | None:
        """Claim the start, or repeated start, a repeated transfer request is owed.

        Returns the claim now held and whether it is for a repeated start, or
        ``None`` when nothing is owed.
        """
        await self._lifetime()
        claims = (self._mint("start"), self._mint("repeat-start"))
        self._held_claims.update(claims)
        try:
            claimed = await self._state.claim_transfer_replay(
                provider_pid, start_claim=claims[0], repeat_claim=claims[1]
            )
        except BaseException as error:
            # Cancelled, say, once either claim may have been set.
            try:
                await self._settle_claim("transfer", provider_pid, claims[0])
            finally:
                await self._settle_claim("transfer", provider_pid, claims[1])
            refusal = self._lifetime_ended("transfer", claims[0]) if isinstance(error, ValueError) else None
            if refusal is None:
                raise
            raise refusal from error
        self._held_claims.difference_update(claim for claim in claims if claim != claimed)
        return None if claimed is None else (claimed, claimed == claims[1])

    async def resume_transfer(self, provider_pid: str, message: dict[str, object], *, consumer: str) -> None:
        """Receive a consumer start message that resumes a suspended transfer.

        As for :meth:`start_transfer`, the agreement's dataset must still be
        served here in the transfer's format; otherwise the transfer keeps its
        state and the error is ``invalid-agreement``. A resume in a state that
        admits none is an invalid transition whatever the catalogue holds.

        :param provider_pid: Provider transfer-process identifier from the route.
        :param message: Transfer-start message JSON.
        :param consumer: Authenticated party identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If the party owns no such
            process, or PIDs, the transition or the agreement's dataset are
            invalid, or a callback of the process stays in flight.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        record = await self._owned_transfer(provider_pid, consumer)
        start = _message_object(message, "transfer")
        _validate_common_message(start, "TransferStartMessage", "transfer")
        self._assert_process_pids(record.provider_pid, record.consumer_pid, provider_pid, start, "transfer")
        if "dataAddress" in start:
            raise DspProtocolError(
                "transfer", 400, "consumer dataAddress is not accepted for HttpData-PULL", code="invalid-data-address"
            )
        agreement = await self._agreement(
            record.consumer, record.agreement_id, record.consumer_expires_at, unavailable=self._store_refusal
        )
        if agreement is None:
            raise process_not_found("transfer")
        expected = frozenset({"SUSPENDED"})
        # The transition is validated first, so that a resume in a wrong state is an
        # invalid transition whatever the catalogue holds; the atomic receive below
        # validates it again.
        # A wait for a callback in flight reads the agreement again: it may have been terminated meanwhile.

        async def agreement_still_valid() -> None:
            found = await self._agreement(
                record.consumer, record.agreement_id, record.consumer_expires_at, unavailable=self._store_refusal
            )
            if found is None:
                raise process_not_found("transfer")
            self._live_publication(*found, record)

        snapshot = await self._admitting(
            "transfer", await self._transfer(provider_pid), expected, agreement_still_valid
        )
        self._live_publication(*agreement, snapshot)
        await self._receive_transfer(snapshot, expected, "STARTED", agreement_still_valid)

    async def receive_transfer_suspension(
        self, provider_pid: str, message: dict[str, object], *, consumer: str
    ) -> None:
        """Receive consumer suspension of a started transfer.

        :param provider_pid: Provider transfer-process identifier from the route.
        :param message: Transfer-suspension message JSON.
        :param consumer: Authenticated party identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If the party owns no such
            process, or PIDs or the transition are invalid, or a callback of the
            process stays in flight.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        record = await self._owned_transfer(provider_pid, consumer)
        suspension = _message_object(message, "transfer")
        _validate_common_message(suspension, "TransferSuspensionMessage", "transfer")
        self._assert_process_pids(record.provider_pid, record.consumer_pid, provider_pid, suspension, "transfer")
        await self._receive_transfer(record, frozenset({"STARTED"}), "SUSPENDED")

    async def receive_transfer_completion(
        self, provider_pid: str, message: dict[str, object], *, consumer: str
    ) -> None:
        """Receive consumer completion of a started transfer.

        :param provider_pid: Provider transfer-process identifier from the route.
        :param message: Transfer-completion message JSON.
        :param consumer: Authenticated party identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If the party owns no such
            process, or PIDs or the transition are invalid, or a callback of the
            process stays in flight.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        record = await self._owned_transfer(provider_pid, consumer)
        completion = _message_object(message, "transfer")
        _validate_common_message(completion, "TransferCompletionMessage", "transfer")
        self._assert_process_pids(record.provider_pid, record.consumer_pid, provider_pid, completion, "transfer")
        await self._receive_transfer(record, frozenset({"STARTED"}), "COMPLETED")

    async def receive_transfer_termination(
        self, provider_pid: str, message: dict[str, object], *, consumer: str
    ) -> None:
        """Receive consumer termination of a nonterminal transfer.

        :param provider_pid: Provider transfer-process identifier from the route.
        :param message: Transfer-termination message JSON.
        :param consumer: Authenticated party identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If the party owns no such
            process, or PIDs or the transition are invalid, or a callback of the
            process stays in flight.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        record = await self._owned_transfer(provider_pid, consumer)
        termination = _message_object(message, "transfer")
        _validate_common_message(termination, "TransferTerminationMessage", "transfer")
        self._assert_process_pids(record.provider_pid, record.consumer_pid, provider_pid, termination, "transfer")
        await self._receive_transfer(record, frozenset({"REQUESTED", "STARTED", "SUSPENDED"}), "TERMINATED")

    async def send_offer(self, provider_pid: str) -> None:
        """Send a provider contract offer and acknowledge ``REQUESTED`` to ``OFFERED``.

        :param provider_pid: Provider negotiation process identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If state or callback delivery is invalid.
        :raises httk.serve.dsp.models.DspTransitionSuperseded: If a concurrent transition won the callback commit.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        await self._send_negotiation(
            provider_pid,
            expected_states=frozenset({"REQUESTED"}),
            target_state="OFFERED",
            path_part="offers",
            transition="offer",
            build=lambda record: {
                "@context": [DSP_CONTEXT],
                "@type": "ContractOfferMessage",
                "providerPid": record.provider_pid,
                "consumerPid": record.consumer_pid,
                "offer": thaw_json(record.policy),
            },
        )

    async def send_agreement(self, provider_pid: str) -> None:
        """Send a provider agreement from ``REQUESTED`` or ``ACCEPTED``.

        The agreement's ``assignee`` is the party that owns the negotiation.
        When the offered dataset is no longer in the catalogue, the provider
        terminates the negotiation instead (code ``invalid-offer``).

        :param provider_pid: Provider negotiation process identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If the offered dataset is
            no longer offered, or state or callback delivery is invalid.
        :raises httk.serve.dsp.models.DspTransitionSuperseded: If a concurrent transition won the callback commit.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        await self._send_agreement(provider_pid, None)

    async def _send_agreement(self, provider_pid: str, claim: str | None) -> None:
        """Send an agreement; with ``claim``, as the automatic step holding it."""
        record = await self._negotiation(provider_pid)
        target = record.policy.get("target")
        if record.state in {"REQUESTED", "ACCEPTED"} and (
            not isinstance(target, str) or self._served_dataset(target) is None
        ):
            reason = "the offered dataset is no longer offered by this provider"
            try:
                await self._terminate_negotiation(
                    provider_pid, code="invalid-offer", reason=reason, abandon=False, claim=claim
                )
            except (DspProtocolError, DspTransitionSuperseded):
                pass
            raise DspProtocolError(
                "negotiation",
                400,
                reason,
                code="invalid-offer",
                provider_pid=record.provider_pid,
                consumer_pid=record.consumer_pid,
            )
        agreement = self._new_agreement(record)
        await self._send_negotiation(
            provider_pid,
            expected_states=frozenset({"REQUESTED", "ACCEPTED"}),
            target_state="AGREED",
            path_part="agreement",
            transition="agreement",
            agreement=agreement,
            claim=claim,
            build=lambda snapshot: {
                "@context": [DSP_CONTEXT],
                "@type": "ContractAgreementMessage",
                "providerPid": snapshot.provider_pid,
                "consumerPid": snapshot.consumer_pid,
                "agreement": serialize_agreement(agreement),
            },
        )

    async def finalize_negotiation(self, provider_pid: str) -> None:
        """Send provider finalization after consumer agreement verification.

        :param provider_pid: Provider negotiation process identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If state or callback delivery is invalid.
        :raises httk.serve.dsp.models.DspTransitionSuperseded: If a concurrent transition won the callback commit.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        await self._finalize_negotiation(provider_pid, None)

    async def _finalize_negotiation(self, provider_pid: str, claim: str | None) -> None:
        """Send finalization; with ``claim``, as the automatic step holding it."""
        await self._send_negotiation(
            provider_pid,
            expected_states=frozenset({"VERIFIED"}),
            target_state="FINALIZED",
            path_part="events",
            transition="finalized",
            claim=claim,
            build=lambda record: {
                "@context": [DSP_CONTEXT],
                "@type": "ContractNegotiationEventMessage",
                "providerPid": record.provider_pid,
                "consumerPid": record.consumer_pid,
                "eventType": "FINALIZED",
            },
        )

    async def terminate_negotiation(
        self,
        provider_pid: str,
        *,
        code: str = "terminated",
        reason: str = "negotiation terminated by provider",
    ) -> None:
        """Send provider termination for any nonterminal negotiation state.

        :param provider_pid: Provider negotiation process identifier.
        :param code: Machine-readable termination code.
        :param reason: Human-readable termination reason.
        :raises httk.serve.dsp.models.DspProtocolError: If state or callback delivery is invalid.
        :raises httk.serve.dsp.models.DspTransitionSuperseded: If a concurrent transition won the callback commit.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        await self._terminate_negotiation(provider_pid, code=code, reason=reason, abandon=False)

    async def _terminate_negotiation(
        self,
        provider_pid: str,
        *,
        code: str,
        reason: str,
        abandon: bool,
        reserved: tuple[NegotiationRecord, str] | None = None,
        claim: str | None = None,
    ) -> None:
        """Send provider termination; with ``abandon``, terminate locally when delivery fails.

        With ``claim``, it is the automatic step holding that claim.
        """
        await self._send_negotiation(
            provider_pid,
            expected_states=frozenset({"REQUESTED", "OFFERED", "ACCEPTED", "AGREED", "VERIFIED"}),
            target_state="TERMINATED",
            path_part="termination",
            transition="termination",
            build=lambda record: {
                "@context": [DSP_CONTEXT],
                "@type": "ContractNegotiationTerminationMessage",
                "providerPid": record.provider_pid,
                "consumerPid": record.consumer_pid,
                "code": code,
                "reason": [reason],
            },
            termination=True,
            abandon=abandon,
            reserved=reserved,
            claim=claim,
        )

    async def start_transfer(self, provider_pid: str) -> None:
        """Send provider transfer start, or resume, with the live pull data address.

        The served catalogue is read again: the agreement's target must still be
        a dataset served here, and its distribution must still have the
        transfer's format. The data address carries that distribution's current
        access URL. Otherwise nothing is sent, the transfer keeps its state and
        the error is ``invalid-agreement``.

        A protected distribution, which has no download URL, is served only by
        the provider's own data plane (see
        :func:`~httk.serve.dsp.data_plane.create_data_plane_app`). Each start of
        such a transfer, including a provider resume, mints a new data
        credential and sends it in the data address's ``endpointProperties`` as
        ``authorization``, with ``authType`` ``bearer`` (DSP 2025-1). Only its
        SHA-256 digest is kept. It replaces the transfer's previous credential
        once the consumer acknowledges the start, and is dropped if the start
        is not delivered; see :meth:`authorize_data_access` for when it is
        accepted.

        :param provider_pid: Provider transfer-process identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If the agreement or its
            dataset no longer authorize the transfer, or state or callback delivery is invalid.
        :raises httk.serve.dsp.models.DspTransitionSuperseded: If a concurrent transition won the callback commit.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        await self._start_transfer(provider_pid)

    async def _repeat_start(self, provider_pid: str, claim: str) -> None:
        """Send a started transfer's start again; that it is not sent is an expected outcome, logged at ``INFO``.

        A start the sender found no capacity for raises :class:`DeferredDelivery`, so it is queued again.
        """
        try:
            await self._start_transfer(provider_pid, repeat=True, claim=claim)
        except DeferredDelivery:
            raise
        except DspProtocolError as error:
            _LOGGER.info(
                "repeated DSP transfer start was not sent or not acknowledged: code=%r providerPid=%r consumerPid=%r",
                error.code,
                error.provider_pid,
                error.consumer_pid,
            )

    async def _start_transfer(self, provider_pid: str, *, repeat: bool = False, claim: str | None = None) -> None:
        """Send a start; with ``repeat``, send a started transfer's start again for a replayed request.

        A repeated start is not a transition: when it is not delivered, for
        whatever reason, the transfer stays ``STARTED`` and in sync, and its
        previous data credential stays valid. With ``claim`` it is the
        automatic step holding that claim, and a start then expects
        ``REQUESTED`` only.
        """
        transfer = await self._transfer(provider_pid)
        # A store that cannot be read defers the start, which is queued again.
        agreement = await self._agreement(
            transfer.consumer,
            transfer.agreement_id,
            transfer.consumer_expires_at,
            unavailable=lambda: DeferredDelivery(
                "transfer",
                503,
                _STORE_REASON,
                code=_STORE_CODE,
                provider_pid=transfer.provider_pid,
                consumer_pid=transfer.consumer_pid,
            ),
            retry=True,
        )
        if agreement is None:
            raise process_not_found("transfer")
        publication = self._live_publication(*agreement, transfer)
        data_address = thaw_json(publication.data_address)
        if not isinstance(data_address, dict):
            raise TypeError("configured data_address must be a JSON object")
        credential_sha256: str | None = None
        if publication.distribution.download_url is None:
            credential = secrets.token_urlsafe(32)
            credential_sha256 = hashlib.sha256(credential.encode("ascii")).hexdigest()
            data_address["endpointProperties"] = [
                {"@type": "EndpointProperty", "name": "authorization", "value": credential},
                {"@type": "EndpointProperty", "name": "authType", "value": "bearer"},
            ]
        if repeat:
            expected = frozenset({"STARTED"})
        else:
            expected = frozenset({"REQUESTED"}) if claim is not None else frozenset({"REQUESTED", "SUSPENDED"})
        await self._send_transfer(
            provider_pid,
            expected_states=expected,
            target_state="STARTED",
            path_part="start",
            transition="repeat-start" if repeat else "start",
            data_credential_sha256=credential_sha256,
            repeat=repeat,
            claim=claim,
            build=lambda record: {
                "@context": [DSP_CONTEXT],
                "@type": "TransferStartMessage",
                "providerPid": record.provider_pid,
                "consumerPid": record.consumer_pid,
                "dataAddress": data_address,
            },
        )

    async def suspend_transfer(
        self,
        provider_pid: str,
        *,
        code: str = "suspended",
        reason: str = "transfer suspended by provider",
    ) -> None:
        """Send provider suspension for a started transfer.

        :param provider_pid: Provider transfer-process identifier.
        :param code: Machine-readable suspension code.
        :param reason: Human-readable suspension reason.
        :raises httk.serve.dsp.models.DspProtocolError: If state or callback delivery is invalid.
        :raises httk.serve.dsp.models.DspTransitionSuperseded: If a concurrent transition won the callback commit.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        await self._send_transfer(
            provider_pid,
            expected_states=frozenset({"STARTED"}),
            target_state="SUSPENDED",
            path_part="suspension",
            transition="suspension",
            build=lambda record: {
                "@context": [DSP_CONTEXT],
                "@type": "TransferSuspensionMessage",
                "providerPid": record.provider_pid,
                "consumerPid": record.consumer_pid,
                "code": code,
                "reason": [reason],
            },
        )

    async def complete_transfer(self, provider_pid: str) -> None:
        """Send provider completion for a started transfer.

        :param provider_pid: Provider transfer-process identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If state or callback delivery is invalid.
        :raises httk.serve.dsp.models.DspTransitionSuperseded: If a concurrent transition won the callback commit.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        await self._send_transfer(
            provider_pid,
            expected_states=frozenset({"STARTED"}),
            target_state="COMPLETED",
            path_part="completion",
            transition="completion",
            build=lambda record: {
                "@context": [DSP_CONTEXT],
                "@type": "TransferCompletionMessage",
                "providerPid": record.provider_pid,
                "consumerPid": record.consumer_pid,
            },
        )

    async def terminate_transfer(
        self,
        provider_pid: str,
        *,
        code: str = "terminated",
        reason: str = "transfer terminated by provider",
    ) -> None:
        """Send provider termination for any nonterminal transfer state.

        :param provider_pid: Provider transfer-process identifier.
        :param code: Machine-readable termination code.
        :param reason: Human-readable termination reason.
        :raises httk.serve.dsp.models.DspProtocolError: If state or callback delivery is invalid.
        :raises httk.serve.dsp.models.DspTransitionSuperseded: If a concurrent transition won the callback commit.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        await self._terminate_transfer(provider_pid, code=code, reason=reason, abandon=False)

    async def _terminate_transfer(
        self,
        provider_pid: str,
        *,
        code: str,
        reason: str,
        abandon: bool,
        reserved: tuple[TransferRecord, str] | None = None,
        claim: str | None = None,
    ) -> None:
        """Send provider termination; with ``abandon``, terminate locally when delivery fails.

        With ``claim``, it is the automatic step holding that claim.
        """
        await self._send_transfer(
            provider_pid,
            expected_states=frozenset({"REQUESTED", "STARTED", "SUSPENDED"}),
            target_state="TERMINATED",
            path_part="termination",
            transition="termination",
            build=lambda record: {
                "@context": [DSP_CONTEXT],
                "@type": "TransferTerminationMessage",
                "providerPid": record.provider_pid,
                "consumerPid": record.consumer_pid,
                "code": code,
                "reason": [reason],
            },
            termination=True,
            abandon=abandon,
            reserved=reserved,
            claim=claim,
        )

    async def _send_negotiation(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        target_state: str,
        path_part: str,
        transition: str,
        build: Callable[[NegotiationRecord], dict[str, JsonValue]],
        agreement: AgreementRecord | None = None,
        termination: bool = False,
        abandon: bool = False,
        reserved: tuple[NegotiationRecord, str] | None = None,
        claim: str | None = None,
    ) -> None:
        """Reserve, deliver, and conditionally commit one negotiation callback.

        With ``abandon``, a failed delivery still enters ``target_state``, out
        of sync. A cancelled delivery, or any other failure between reservation
        and acknowledgement, is recorded as failed, so that the reservation
        never outlives it; so is an acknowledged delivery whose commit fails or
        is cancelled. One cancelled at the worker's shutdown settles nothing,
        leaving its reservation and claim to recovery. A delivery the sender found no capacity for was
        never attempted: it raises :class:`DeferredDelivery` and changes
        nothing, releasing a reservation it made itself and keeping one
        ``reserved`` by the caller (a snapshot and token of
        :meth:`~httk.serve.dsp.state.DspStateHandler.reserve_negotiation` or
        :meth:`~httk.serve.dsp.state.DspStateHandler.reserve_expired`). A
        finalization first stores its agreement (see :meth:`_store_agreement`),
        and is deferred the same way when the store fails.
        A non-termination callback that fails is followed by the provider's
        termination of the process (see :meth:`_terminate_after_failure`).

        With ``claim`` it is the automatic step holding that claim: it reserves
        with it, and a failure clears it or hands it to the follow-up
        termination; without, it is a manual operation, which leaves the
        process's claim alone.
        """
        failed_state = target_state if abandon else None
        failed_claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED if claim is None else None
        token = await self._token(transition) if reserved is None else reserved[1]
        if reserved is None:
            self._held_tokens.add(token)
        try:
            if reserved is not None:
                record = reserved[0]
            else:
                try:
                    record, token = await self._state.reserve_negotiation(
                        provider_pid,
                        expected_states=expected_states,
                        transition=transition,
                        token=token,
                        claim=claim,
                        durable=self._agreement_store is not None,
                    )
                except KeyError as error:
                    raise process_not_found("negotiation") from error
                except TransitionRejected as error:
                    raise self._transition_error("negotiation", provider_pid, error) from error
                except ValueError as error:
                    refusal = self._lifetime_ended("negotiation", token)
                    if refusal is None:
                        raise
                    raise refusal from error
                except BaseException:
                    # Cancelled, say, once the reservation may have been made: nothing was sent.
                    await self._state.release_negotiation(provider_pid, token)
                    raise
            if transition == "finalized":
                try:
                    stored = await self._store_agreement(record)
                except BaseException:
                    # Cancelled, say, once a started save has completed: nothing was sent, so the
                    # reservation is released even at shutdown, and recovery finalizes under the claim.
                    if reserved is None:
                        await self._state.release_negotiation(provider_pid, token)
                    raise
                if not stored:
                    # A store failure is never the consumer's: the finalization is deferred, as for no capacity.
                    if reserved is None:
                        await self._state.release_negotiation(provider_pid, token)
                    raise DeferredDelivery(
                        "negotiation",
                        503,
                        _STORE_REASON,
                        code=_STORE_CODE,
                        provider_pid=record.provider_pid,
                        consumer_pid=record.consumer_pid,
                    )
            try:
                await deliver_with_retries(
                    self._sender,
                    callback_url(
                        record.callback_address, f"/negotiations/{quote(record.consumer_pid, safe='')}/{path_part}"
                    ),
                    build(record),
                )
            except CallbackCapacityError as error:
                if reserved is None:
                    await self._state.release_negotiation(provider_pid, token)
                raise DeferredDelivery(
                    "negotiation",
                    503,
                    _CAPACITY_REASON,
                    code="callback-capacity",
                    provider_pid=record.provider_pid,
                    consumer_pid=record.consumer_pid,
                ) from error
            except asyncio.CancelledError:
                if not _at_shutdown():
                    await self._state.fail_negotiation(
                        provider_pid,
                        token,
                        detail="callback delivery was cancelled",
                        retries=0,
                        state=failed_state,
                        now=self._settled_at("negotiation", failed_state),
                        claim=failed_claim,
                    )
                raise
            except CallbackTransportError as error:
                follow_up = None if termination else self._follow_up_claim(claim)
                try:
                    await self._state.fail_negotiation(
                        provider_pid,
                        token,
                        detail=error.detail,
                        retries=2,
                        state=failed_state,
                        now=self._settled_at("negotiation", failed_state),
                        claim=failed_claim if follow_up is None else follow_up,
                    )
                except BaseException:
                    if follow_up is not None and not _at_shutdown():
                        await self._settle_claim("negotiation", provider_pid, follow_up)
                    raise
                if not termination:
                    await self._terminate_after_failure("negotiation", record, error.detail, follow_up)
                raise DspProtocolError(
                    "negotiation",
                    502,
                    "callback delivery failed",
                    code="callback-failed",
                    provider_pid=record.provider_pid,
                    consumer_pid=record.consumer_pid,
                ) from error
            except BaseException as error:
                await self._state.fail_negotiation(
                    provider_pid,
                    token,
                    detail=f"callback failed: {type(error).__name__}",
                    retries=0,
                    state=failed_state,
                    now=self._settled_at("negotiation", failed_state),
                    claim=failed_claim,
                )
                raise
            try:
                committed = await self._state.commit_negotiation(
                    provider_pid,
                    token,
                    state=target_state,
                    agreement=agreement,
                    now=self._settled_at("negotiation", target_state),
                )
            except BaseException as error:
                # Cancelled, say, before the commit returned: a commit that did happen is left as it is.
                if not _at_shutdown():
                    await self._state.fail_negotiation(
                        provider_pid,
                        token,
                        detail=f"acknowledged callback was not recorded: {type(error).__name__}",
                        retries=0,
                        state=failed_state,
                        now=self._settled_at("negotiation", failed_state),
                        claim=failed_claim,
                    )
                raise
        finally:
            if reserved is None:
                self._held_tokens.discard(token)
        if not committed:
            raise DspTransitionSuperseded("callback transition was superseded")

    async def _send_transfer(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        target_state: str,
        path_part: str,
        transition: str,
        build: Callable[[TransferRecord], dict[str, JsonValue]],
        termination: bool = False,
        abandon: bool = False,
        data_credential_sha256: str | None = None,
        repeat: bool = False,
        reserved: tuple[TransferRecord, str] | None = None,
        claim: str | None = None,
    ) -> None:
        """Reserve, deliver, and conditionally commit one transfer callback.

        With ``abandon``, a failed delivery still enters ``target_state``, out
        of sync. A cancelled delivery, or any other failure between reservation
        and acknowledgement, or of the commit after it, is recorded as failed,
        so that the reservation never outlives it, and a data credential it
        carries is no longer accepted; except one cancelled at the worker's
        shutdown, which settles nothing, as for :meth:`_send_negotiation`. With ``repeat`` the callback is no transition: any failure
        only releases the reservation, leaving state and delivery health as
        they were, and nothing is terminated. A delivery the sender found no
        capacity for was never attempted: it raises :class:`DeferredDelivery`
        and changes nothing, releasing a reservation it made itself (with its
        data credential) and keeping one ``reserved`` by the caller. A
        callback that is neither a termination nor a repeat and fails is
        followed by the provider's termination of the transfer (see
        :meth:`_terminate_after_failure`). ``claim`` is as for
        :meth:`_send_negotiation`.
        """
        failed_claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED if claim is None else None

        async def failed(detail: str, retries: int, kept: str | None | ClaimUnchanged = failed_claim) -> None:
            if repeat:
                await self._state.release_transfer(provider_pid, token, claim=kept)
            else:
                failed_state = target_state if abandon else None
                await self._state.fail_transfer(
                    provider_pid,
                    token,
                    detail=detail,
                    retries=retries,
                    state=failed_state,
                    now=self._settled_at("transfer", failed_state),
                    claim=kept,
                )

        token = await self._token(transition) if reserved is None else reserved[1]
        if reserved is None:
            self._held_tokens.add(token)
        try:
            if reserved is not None:
                record = reserved[0]
            else:
                try:
                    record, token = await self._state.reserve_transfer(
                        provider_pid,
                        expected_states=expected_states,
                        transition=transition,
                        token=token,
                        data_credential_sha256=data_credential_sha256,
                        claim=claim,
                    )
                except KeyError as error:
                    raise process_not_found("transfer") from error
                except TransitionRejected as error:
                    raise self._transition_error("transfer", provider_pid, error) from error
                except ValueError as error:
                    refusal = self._lifetime_ended("transfer", token)
                    if refusal is None:
                        raise
                    raise refusal from error
                except BaseException:
                    # Cancelled, say, once the reservation may have been made: nothing was sent.
                    await self._state.release_transfer(provider_pid, token)
                    raise
            try:
                await deliver_with_retries(
                    self._sender,
                    callback_url(
                        record.callback_address, f"/transfers/{quote(record.consumer_pid, safe='')}/{path_part}"
                    ),
                    build(record),
                )
            except CallbackCapacityError as error:
                if reserved is None:
                    await self._state.release_transfer(provider_pid, token)
                raise DeferredDelivery(
                    "transfer",
                    503,
                    _CAPACITY_REASON,
                    code="callback-capacity",
                    provider_pid=record.provider_pid,
                    consumer_pid=record.consumer_pid,
                ) from error
            except asyncio.CancelledError:
                if not _at_shutdown():
                    await failed("callback delivery was cancelled", 0)
                raise
            except CallbackTransportError as error:
                follow_up = None if termination or repeat else self._follow_up_claim(claim)
                try:
                    await failed(error.detail, 2, failed_claim if follow_up is None else follow_up)
                except BaseException:
                    if follow_up is not None and not _at_shutdown():
                        await self._settle_claim("transfer", provider_pid, follow_up)
                    raise
                if not termination and not repeat:
                    await self._terminate_after_failure("transfer", record, error.detail, follow_up)
                raise DspProtocolError(
                    "transfer",
                    502,
                    "callback delivery failed",
                    code="callback-failed",
                    provider_pid=record.provider_pid,
                    consumer_pid=record.consumer_pid,
                ) from error
            except BaseException as error:
                await failed(f"callback failed: {type(error).__name__}", 0)
                raise
            try:
                committed = await self._state.commit_transfer(
                    provider_pid, token, state=target_state, now=self._settled_at("transfer", target_state)
                )
            except BaseException as error:
                # Cancelled, say, before the commit returned: a commit that did happen is left as it is.
                if not _at_shutdown():
                    await failed(f"acknowledged callback was not recorded: {type(error).__name__}", 0)
                raise
        finally:
            if reserved is None:
                self._held_tokens.discard(token)
        if not committed:
            raise DspTransitionSuperseded("callback transition was superseded")

    async def _store_agreement(self, record: NegotiationRecord) -> bool:
        """Store the agreement of a negotiation whose finalization is reserved, before the finalization is sent.

        Only an agreement of a party that never expires is stored; saving it
        again stores nothing new, by the store's content deduplication. A
        failing store is tried three times in all, ``_AGREEMENT_STORE_DELAYS``
        apart. A started save completes before a cancellation propagates.

        :param record: Snapshot of the verified negotiation.
        :return: Whether the finalization may be sent: ``False`` when every
            try failed, which is logged at ``ERROR``.
        """
        if record.consumer_expires_at is not None:
            return True
        store: Any = self._agreement_store  # an EntryStore found writable at construction
        if store is None:
            if not self._warned_unstored_agreement:
                self._warned_unstored_agreement = True
                _LOGGER.warning(
                    "a DSP agreement of a party that never expires was finalized without an agreement_store: "
                    "it is lost at a restart"
                )
            return True
        agreement = record.agreement
        assert agreement is not None, "a verified negotiation carries its agreement"
        save = partial(store.save, _agreement_row(agreement, record, void=False))
        delays = iter(_AGREEMENT_STORE_DELAYS)
        while True:
            try:
                await _in_thread(save)
            except Exception:
                delay = next(delays, None)
                if delay is None:
                    _LOGGER.exception(
                        "storing a finalized DSP agreement failed; its finalization is deferred: providerPid=%r",
                        record.provider_pid,
                    )
                    return False
                _LOGGER.warning("storing a finalized DSP agreement failed; it is tried again", exc_info=True)
            else:
                return True
            await asyncio.sleep(delay)

    async def _write_voids(self) -> int:
        """Write the void of every stored agreement whose negotiation was terminated, then clear its ``void_due``.

        A void row is written even when no row of the agreement was stored,
        and writing it again changes nothing. The first void that fails ends
        the run, logged once at ``ERROR``; a later sweep writes the voids
        left, and until then their negotiations are not evicted.

        :return: Number of voids written.
        """
        store: Any = self._agreement_store  # an EntryStore found writable at construction
        if store is None:
            return 0
        written = 0
        for record in await self._state.voids_due():
            agreement = record.agreement
            if agreement is not None:  # always: its finalization was attempted
                try:
                    await _in_thread(partial(store.save, _agreement_row(agreement, record, void=True)))
                except Exception:
                    _LOGGER.exception(
                        "writing the void of a terminated DSP agreement failed; a later sweep writes the voids "
                        "due: providerPid=%r",
                        record.provider_pid,
                    )
                    break
            await self._state.void_done(record.provider_pid)
            written += 1
        return written

    async def _agreement(
        self,
        consumer: str,
        agreement_id: str,
        consumer_expires_at: datetime | None,
        *,
        unavailable: Callable[[], DspProtocolError] | None = None,
        retry: bool = False,
    ) -> tuple[AgreementRecord, bool] | None:
        """Return a party's agreement and whether it is valid, or ``None`` when the party has no such agreement.

        An agreement is valid when its finalization was attempted and its
        negotiation is not terminated. A live negotiation decides; without
        one, for a party that never expires, the agreement store does: valid
        while a row of the agreement exists and none is void. A party that
        expires is never looked up in the store, which holds none of its
        agreements. With ``retry`` a failing store read is tried three times
        in all, ``_AGREEMENT_STORE_DELAYS`` apart; a read that still fails
        raises ``unavailable()``, or its own exception without it. The read
        has no side effect, so a cancellation abandons it.
        """
        found = await self._state.agreement(consumer, agreement_id)
        store = self._agreement_store
        if found is not None or store is None or consumer_expires_at is not None:
            return found
        delays = iter(_AGREEMENT_STORE_DELAYS if retry else ())
        while True:
            try:
                stored = await asyncio.to_thread(_agreement_rows, store, agreement_id)
                break
            except Exception as error:
                delay = next(delays, None)
                if delay is None:
                    if unavailable is None:
                        raise
                    _LOGGER.exception("reading the DSP agreement store failed")
                    raise unavailable() from error
                _LOGGER.warning("reading the DSP agreement store failed; it is tried again", exc_info=True)
            await asyncio.sleep(delay)
        rows = [row for row in stored if row.assignee == consumer]
        if not rows:
            return None
        return _stored_agreement(rows[0]), not any(row.void for row in rows)

    def _follow_up_claim(self, claim: str | None) -> str | None:
        """Mint and hold the claim of the termination that follows a failed automatic step, when it is queued.

        Only an automatic step (holding ``claim``) inside a scheduled delivery
        queues its follow-up termination; the claim is set by the failure that
        records it.
        """
        if claim is None or running_delivery() is None or self._current_scheduler() is None:
            return None
        follow_up = self._mint("termination")  # its delivery's lifetime registered it
        self._held_claims.add(follow_up)
        return follow_up

    async def _terminate_after_failure(
        self, kind: ProcessKind, record: NegotiationRecord | TransferRecord, detail: str, claim: str | None
    ) -> None:
        """Terminate, as the provider, a process whose callback failed, with code ``callback-failed``.

        With ``claim``, the claim :meth:`_follow_up_claim` minted and the
        failure set, the termination is queued as a separate background
        delivery holding it, in the same party's queue, never refused, so that
        the failed delivery's slot is not held for a second callback; without,
        it is sent before this returns. Its own failure leaves the process out
        of sync, as it was.
        """
        provider_pid = record.provider_pid
        if claim is None:
            terminate = self.terminate_negotiation if kind == "negotiation" else self.terminate_transfer
            try:
                await terminate(provider_pid, code="callback-failed", reason=detail)
            except (DspProtocolError, DspTransitionSuperseded):
                pass
            return
        attempt = self._claimed_termination(kind, provider_pid, detail)
        delivery = self._claimed_delivery(
            record.consumer, kind, provider_pid, record.callback_address, claim, attempt, background=True
        )
        # The running loop's scheduler, which _follow_up_claim found.
        self._scheduler().submit(delivery, admitted=False)

    def _claimed_termination(self, kind: ProcessKind, provider_pid: str, reason: str) -> _ClaimedCallback:
        """Return the automatic termination, code ``callback-failed``, of a process whose claim it holds.

        Its own failure leaves the process as it is, out of sync.
        """
        send = self._terminate_negotiation if kind == "negotiation" else self._terminate_transfer

        async def attempt(held: str) -> None:
            try:
                await send(provider_pid, code="callback-failed", reason=reason, abandon=False, claim=held)
            except DeferredDelivery:
                raise
            except (DspProtocolError, DspTransitionSuperseded):
                return

        return attempt

    def _schedule(
        self,
        batch: _AutomaticBatch | None,
        admission: _Admission,
        kind: ProcessKind,
        provider_pid: str,
        callback: str,
        action: _ClaimedCallback,
    ) -> None:
        """Hand an admitted automatic callback, and its claim, to the response's holder, or to the scheduler at once."""
        claim = admission.claim
        assert claim is not None, "an automatic callback is scheduled only under its claim"
        delivery = self._claimed_delivery(admission.party, kind, provider_pid, callback, claim, action)
        scheduler = admission.scheduler
        admission.held = False
        admission.claim = None
        if batch is None:
            scheduler.submit(delivery, admitted=True)
        else:
            # The process is busy from now on, so that eviction keeps it for the response's hook.
            scheduler.hold_process(delivery.process)
            batch.deliveries.append((scheduler, delivery))

    def _claimed_delivery(
        self,
        party: str,
        kind: ProcessKind,
        provider_pid: str,
        callback: str,
        claim: str,
        action: _ClaimedCallback,
        *,
        background: bool = False,
    ) -> Delivery:
        """Build the delivery of an automatic step this worker holds ``claim`` for.

        Once settled, delivered or not, it disowns the claim, and stops
        holding it; a deferred attempt queued again keeps it, and so does one
        dropped or cancelled at the worker's shutdown, for recovery.
        """

        async def run() -> None:
            settled = True
            try:
                await self._run_automatic(action(claim))
            except DeferredDelivery:
                settled = False
                raise
            finally:
                if settled and not delivery.shutdown:
                    await self._settle_claim(kind, provider_pid, claim)

        async def exhausted(deferred: DeferredDelivery) -> None:
            try:
                self._log_undelivered(deferred)
            finally:
                await self._settle_claim(kind, provider_pid, claim)

        async def cancelled() -> None:
            if not delivery.shutdown:
                await self._settle_claim(kind, provider_pid, claim)

        delivery = Delivery(
            party=party,
            process=(kind, provider_pid),
            host=_callback_host(callback),
            run=run,
            exhausted=exhausted,
            cancelled=cancelled,
            background=background,
        )
        return delivery

    @staticmethod
    def _log_undelivered(deferred: DeferredDelivery) -> None:
        """Log a callback given up for lack of delivery capacity, or because the agreement store failed."""
        if deferred.code == _STORE_CODE:
            _LOGGER.error(
                "automatic DSP finalization was not delivered: its agreement could not be stored; "
                "providerPid=%r consumerPid=%r"
                if deferred.kind == "negotiation"
                else "automatic DSP transfer start was not delivered: its agreement could not be read from the "
                "agreement store; providerPid=%r consumerPid=%r",
                deferred.provider_pid,
                deferred.consumer_pid,
            )
            return
        _LOGGER.warning(
            "automatic DSP callback was not delivered: the callback sender had no capacity; "
            "kind=%s providerPid=%r consumerPid=%r",
            deferred.kind,
            deferred.provider_pid,
            deferred.consumer_pid,
        )

    async def _release_reservation(self, kind: ProcessKind, provider_pid: str, token: str) -> None:
        """Release a reservation that changes nothing."""
        if kind == "negotiation":
            await self._state.release_negotiation(provider_pid, token)
        else:
            await self._state.release_transfer(provider_pid, token)

    def _current_lifetime(self, token: str) -> bool:
        """Return whether ``token`` was minted by the current lifetime of this worker."""
        return token.partition(":")[0] == self._worker

    def _lifetime_ended(self, kind: ErrorKind, token: str | None) -> DspProtocolError | None:
        """Return the refusal of a request whose token's lifetime has ended meanwhile, or ``None`` for a current one.

        A state handler refusing such a token with :class:`ValueError` found
        its worker dead in a shutdown race: the consumer may retry, so it is
        answered as the contract's retryable ``429``.
        """
        if token is None or self._current_lifetime(token):
            return None
        return DspProtocolError(kind, 429, _UNAVAILABLE_REASON, code="service-unavailable")

    @staticmethod
    def _store_refusal() -> DspProtocolError:
        """Return the retryable ``429`` refusal of a transfer request the agreement store could not answer."""
        return DspProtocolError("transfer", 429, _STORE_REASON, code="service-unavailable")

    @staticmethod
    def _too_many_processes(kind: ErrorKind) -> DspProtocolError:
        """Return the ``429`` refusal of a request for a process beyond the process limits."""
        return DspProtocolError(kind, 429, _PROCESSES_REASON, code="too-many-processes")

    async def _run_automatic(self, callback: Awaitable[None]) -> None:
        """Consume expected callback failures after delivery state has been recorded.

        A :class:`DeferredDelivery` propagates to the scheduler, which queues
        the callback again.
        """
        try:
            await callback
        except asyncio.CancelledError:
            raise
        except DeferredDelivery:
            raise
        except DspTransitionSuperseded:
            _LOGGER.info("automatic DSP callback transition was superseded")
            return
        except DspProtocolError as error:
            _LOGGER.warning(
                "automatic DSP callback failed: kind=%s code=%r providerPid=%r consumerPid=%r",
                error.kind,
                error.code,
                error.provider_pid,
                error.consumer_pid,
            )
            return
        except Exception:
            _LOGGER.exception("unexpected automatic DSP callback failure")

    async def _negotiation(self, provider_pid: str) -> NegotiationRecord:
        """Resolve one negotiation for a provider transition or raise the missing error."""
        try:
            return await self._state.negotiation(provider_pid)
        except KeyError as error:
            raise process_not_found("negotiation") from error

    async def _transfer(self, provider_pid: str) -> TransferRecord:
        """Resolve one transfer for a provider transition or raise the missing error."""
        try:
            return await self._state.transfer(provider_pid)
        except KeyError as error:
            raise process_not_found("transfer") from error

    async def _owned_negotiation(self, provider_pid: str, consumer: str) -> NegotiationRecord:
        """Resolve a party's own negotiation; another party's is indistinguishable from none."""
        record = await self._negotiation(provider_pid)
        if record.consumer != consumer:
            raise process_not_found("negotiation")
        return record

    async def _owned_transfer(self, provider_pid: str, consumer: str) -> TransferRecord:
        """Resolve a party's own transfer; another party's is indistinguishable from none."""
        record = await self._transfer(provider_pid)
        if record.consumer != consumer:
            raise process_not_found("transfer")
        return record

    def _live_publication(self, agreement: AgreementRecord, valid: bool, transfer: TransferRecord) -> DatasetProfile:
        """Return the served dataset a transfer may still pull, read from the live catalogue.

        :param agreement: Agreement authorizing the transfer.
        :param valid: Whether the agreement is valid.
        :param transfer: Transfer to be started or resumed.
        :return: The live dataset publication of the agreement's target.
        :raises httk.serve.dsp.models.DspProtocolError: ``invalid-agreement`` unless
            the agreement is valid and its dataset is served here in the transfer's format.
        """
        publication = self._served_dataset(agreement.target)
        if not valid or publication is None or publication.distribution.format != transfer.format:
            raise DspProtocolError(
                "transfer",
                400,
                "a finalized agreement for a dataset served here in the transfer's format is required",
                code="invalid-agreement",
                provider_pid=transfer.provider_pid,
                consumer_pid=transfer.consumer_pid,
            )
        return publication

    def _served_dataset(self, dataset_id: str) -> DatasetProfile | None:
        """Return the live catalogue dataset with ``dataset_id`` served through this provider, if any.

        A dataset held at another connector is not served here. Source failures propagate.
        """
        datasets_by_id, _datasets_by_offer = self._served_datasets()
        profile = datasets_by_id.get(dataset_id)
        if profile is None or profile.data_service.id != self.config.service_id:
            return None
        return profile

    async def _waiting_out_callback[R: (NegotiationRecord, TransferRecord)](
        self,
        kind: ProcessKind,
        owned: R,
        attempt: Callable[[], Awaitable[R]],
        *,
        terminating: bool = False,
        recheck: Callable[[], Awaitable[None]] | None = None,
    ) -> R:
        """Run a consumer message's ``attempt``, trying again while a callback of its process is in flight.

        ``owned`` is the party's process as read for the message. Each try is
        the whole atomic step again, and the state handler is polled from the
        event loop, never waited on inside a call, since the callback may be
        another worker's; a verification keeps its finalization's admission
        and claim meanwhile. Before each try after a pause the party's expiry
        is checked again, as the provider's clock reads it (a failing clock is
        logged once and skips that check), and so is what
        ``recheck`` checks, which raises to refuse the message. A ``terminating``
        message that waited and then finds the process terminated succeeds,
        as a repeated termination. See the class description for the bound
        and the caps.
        """
        try:
            return await attempt()
        except _CallbackPending:
            pass
        bound = self._limits[_WAIT_LIMIT]
        key: tuple[ProcessKind, str] = (kind, owned.provider_pid)
        consumer = owned.consumer
        if (
            not bound
            or key in self._callback_waits
            or self._callback_waiters.get(consumer, 0) >= self._limits["pending_callback_waiters_per_party"]
        ):
            raise self._callback_in_flight(kind)
        self._callback_waits.add(key)
        self._callback_waiters[consumer] = self._callback_waiters.get(consumer, 0) + 1
        try:
            deadline = time.monotonic() + bound
            pause, longest = _PENDING_POLLS
            clock_failed = False
            while True:
                await asyncio.sleep(max(0.0, min(pause, deadline - time.monotonic())))
                expires_at = owned.consumer_expires_at
                if expires_at is not None:
                    try:
                        expired = not self._now() < expires_at
                    except Exception:
                        if not clock_failed:
                            _LOGGER.exception(
                                "utc_clock failed while a DSP %s message waited for a callback in flight; "
                                "its party's expiry is not checked on that try",
                                kind,
                            )
                        clock_failed, expired = True, False
                    if expired:
                        raise _AuthorizationExpired(kind)
                if recheck is not None:
                    await recheck()
                try:
                    return await attempt()
                except _CallbackPending as error:
                    if time.monotonic() >= deadline:
                        raise self._callback_in_flight(kind) from error
                except TransitionRejected:
                    if terminating:
                        current = await self._read_again(owned)
                        if current.state == "TERMINATED":
                            return current
                    raise
                pause = min(2 * pause, longest)
        finally:
            self._callback_waits.discard(key)
            self._callback_waiters[consumer] -= 1
            if not self._callback_waiters[consumer]:
                del self._callback_waiters[consumer]

    async def _read_again[R: (NegotiationRecord, TransferRecord)](self, record: R) -> R:
        """Read ``record``'s process again."""
        if isinstance(record, NegotiationRecord):
            return await self._negotiation(record.provider_pid)
        return await self._transfer(record.provider_pid)

    @staticmethod
    def _callback_in_flight(kind: ErrorKind) -> DspProtocolError:
        """Return the retryable ``429`` refusal of a consumer message whose process has a callback in flight."""
        return _RetryAfter(kind, _PENDING_REASON, code="service-unavailable", retry_after=_PENDING_RETRY_AFTER)

    async def _admitting[R: (NegotiationRecord, TransferRecord)](
        self,
        kind: ProcessKind,
        record: R,
        expected_states: frozenset[str],
        recheck: Callable[[], Awaitable[None]] | None = None,
    ) -> R:
        """Return a snapshot of ``record``'s process admitting a consumer transition, waiting out a callback in flight.

        ``record`` is the snapshot just read; it is read again only while a
        callback is in flight, and then ``recheck`` runs once the transition
        is admitted again. A transition the snapshot does not admit is an
        invalid transition.
        """

        async def admitted() -> R:
            current = await self._read_again(record)
            assert_transition(current, expected_states, allow_out_of_sync=False)
            if recheck is not None:
                await recheck()
            return current

        try:
            try:
                assert_transition(record, expected_states, allow_out_of_sync=False)
            except _CallbackPending:
                return await self._waiting_out_callback(kind, record, admitted)
        except TransitionRejected as error:
            raise self._transition_error(kind, record.provider_pid, error) from error
        return record

    async def _receive_negotiation(
        self,
        owned: NegotiationRecord,
        expected_states: frozenset[str],
        state: str,
        *,
        claim: str | None = None,
    ) -> NegotiationRecord:
        """Atomically accept a party's inbound negotiation transition, setting ``claim`` if the process holds none.

        ``owned`` is the party's negotiation as read for the message.
        """
        provider_pid = owned.provider_pid
        now = self._settled_at("negotiation", state)
        try:
            return await self._waiting_out_callback(
                "negotiation",
                owned,
                lambda: self._state.receive_negotiation(
                    provider_pid, expected_states=expected_states, state=state, now=now, claim=claim
                ),
                terminating=state == "TERMINATED",
            )
        except KeyError as error:
            raise process_not_found("negotiation") from error
        except TransitionRejected as error:
            raise self._transition_error("negotiation", provider_pid, error) from error
        except ValueError as error:
            refusal = self._lifetime_ended("negotiation", claim)
            if refusal is None:
                raise
            raise refusal from error

    async def _receive_transfer(
        self,
        owned: TransferRecord,
        expected_states: frozenset[str],
        state: str,
        recheck: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Atomically accept a party's inbound transfer transition; ``owned`` is its transfer as read for the message.

        ``recheck`` runs again before each try after waiting for a callback in flight.
        """
        provider_pid = owned.provider_pid
        now = self._settled_at("transfer", state)
        try:
            await self._waiting_out_callback(
                "transfer",
                owned,
                lambda: self._state.receive_transfer(
                    provider_pid, expected_states=expected_states, state=state, now=now
                ),
                terminating=state == "TERMINATED",
                recheck=recheck,
            )
        except KeyError as error:
            raise process_not_found("transfer") from error
        except TransitionRejected as error:
            raise self._transition_error("transfer", provider_pid, error) from error

    def _validate_offer(self, value: object, kind: ErrorKind) -> Mapping[str, FrozenJsonValue]:
        """Require the exact advertised policy with only its mandated top target.

        The message offer is only compared with the advertised one: the
        returned policy is the server's own serialization, so what is stored
        and later sent carries the server's member order and value types,
        never the consumer's copy.
        """
        if not isinstance(value, Mapping):
            raise DspProtocolError(kind, 400, "offer must be a JSON object", code="invalid-offer")
        try:
            frozen = freeze_json(value)
        except (TypeError, ValueError) as error:
            raise DspProtocolError(kind, 400, "offer must hold only JSON values", code="invalid-offer") from error
        if not isinstance(frozen, Mapping):
            raise DspProtocolError(kind, 400, "offer must be a JSON object", code="invalid-offer")
        policy = thaw_json(frozen)
        if not isinstance(policy, dict):
            raise DspProtocolError(kind, 400, "offer must be a JSON object", code="invalid-offer")
        offer_id = policy.get("@id")
        _datasets_by_id, datasets_by_offer = self._served_datasets()
        profile = datasets_by_offer.get(offer_id) if isinstance(offer_id, str) else None
        if profile is None:
            raise DspProtocolError(kind, 400, "offer is not advertised by this catalogue", code="invalid-offer")
        if profile.data_service.id != self.config.service_id:
            raise DspProtocolError(
                kind,
                400,
                "offer is negotiated at the dataset's own access service, not at this connector",
                code="invalid-offer",
            )
        if policy.get("target") != profile.dataset.id:
            raise DspProtocolError(kind, 400, "offer target must match its catalogue dataset", code="invalid-target")
        self._reject_contained_targets(policy)
        expected = self.catalogue_policy.serialize_offer(profile.offer, include_target=True)
        if policy != expected:
            raise DspProtocolError(
                kind, 400, "offer does not exactly match the advertised policy", code="invalid-offer"
            )
        advertised = freeze_json(expected)
        if not isinstance(advertised, Mapping):
            raise TypeError("the catalogue policy must serialize an offer as a JSON object")
        return advertised

    @staticmethod
    def _reject_contained_targets(policy: Mapping[str, object]) -> None:
        """Reject target properties below the message offer's top-level policy.

        The walk is iterative, so an arbitrarily deep offer cannot exhaust the
        interpreter stack. ``policy`` is a fresh thawed copy, so it contains no cycle.
        """
        pending: list[object] = [value for name, value in policy.items() if name != "target"]
        while pending:
            value = pending.pop()
            if isinstance(value, Mapping):
                if "target" in value:
                    raise DspProtocolError(
                        "negotiation", 400, "contained policy rules must not have targets", code="invalid-target"
                    )
                pending.extend(value.values())
            elif isinstance(value, list | tuple):
                pending.extend(value)

    def _new_agreement(self, record: NegotiationRecord) -> AgreementRecord:
        """Create a unique UTC agreement by copying the accepted static policy."""
        policy = thaw_json(record.policy)
        if not isinstance(policy, dict):
            raise TypeError("negotiation policy must be a JSON object")
        policy["@id"] = self._next_identifier()
        policy["@type"] = "Agreement"
        target = policy.get("target")
        if not isinstance(target, str):
            raise TypeError("negotiation policy must target a dataset")
        policy["target"] = target
        policy["assigner"] = self.config.participant_id
        policy["assignee"] = record.consumer
        policy["timestamp"] = self._agreement_timestamp()
        agreement_id = policy["@id"]
        timestamp = policy["timestamp"]
        if not isinstance(agreement_id, str) or not isinstance(timestamp, str):
            raise TypeError("agreement identifiers and timestamps must be strings")
        frozen = freeze_json(policy)
        if not isinstance(frozen, Mapping):
            raise TypeError("agreement policy must be a JSON object")
        return AgreementRecord(
            id=agreement_id,
            policy=frozen,
            target=target,
            assigner=self.config.participant_id,
            assignee=record.consumer,
            timestamp=timestamp,
        )

    @staticmethod
    def _assert_process_pids(
        known_provider_pid: str,
        known_consumer_pid: str,
        path_provider_pid: str,
        message: Mapping[str, object],
        kind: ErrorKind,
    ) -> None:
        """Correlate route and message PIDs against the stored process snapshot."""
        if path_provider_pid != known_provider_pid or message.get("providerPid") != known_provider_pid:
            raise DspProtocolError(kind, 400, "providerPid does not match the process", code="invalid-pid")
        if message.get("consumerPid") != known_consumer_pid:
            raise DspProtocolError(kind, 400, "consumerPid does not match the process", code="invalid-pid")

    @staticmethod
    def _transition_error(kind: ErrorKind, provider_pid: str, error: TransitionRejected) -> DspProtocolError:
        """Map locked-state rejection to the documented invalid-transition response."""
        return DspProtocolError(kind, 400, str(error), code="invalid-transition", provider_pid=provider_pid)


__all__ = ["DspProvider", "UtcClock", "UuidFactory", "catalogue_fingerprint"]
