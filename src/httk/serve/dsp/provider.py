"""In-memory business implementation of the constrained DSP provider."""

import asyncio
import hashlib
import json
import logging
import re
import secrets
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from urllib.parse import quote
from uuid import UUID, uuid4

from httk.store import EntryStore

from httk.serve.http.identifiers import is_visible_ascii_identifier, urn_uuid, xsd_utc_timestamp
from httk.serve.http.limits import resolve_limits
from httk.serve.http.webhook import (
    PinnedHttpsJsonPoster,
    WebhookTransportError,
    check_callback_url,
    deliver_with_retries,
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
from .errors import ProcessKind, process_not_found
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
from .serializers import (
    serialize_agreement,
    serialize_negotiation,
    serialize_transfer,
    version_document,
)
from .state import DspState, TransitionRejected

type UuidFactory = Callable[[], UUID | str]
type UtcClock = Callable[[], datetime]
type _AutomaticCallback = Callable[[], Awaitable[None]]

_EXPIRED_CODE = "authorization-expired"
_EXPIRED_REASON = "the consumer's authorization expired"
_EXPIRY_DELIVERIES = 4
"""Most termination callbacks to expired consumers in flight at once."""

_LOGGER = logging.getLogger(__name__)

_PAGE_NUMBER = re.compile(r"0|[1-9][0-9]{0,17}", re.ASCII)
"""A canonical page number, short enough to convert without hitting the integer-string limit."""

_CALLBACK_REASON = "callbackAddress must be an admissible HTTPS URL of bounded length"


def catalogue_fingerprint(document: Mapping[str, JsonValue]) -> str:
    """Return the snapshot fingerprint of a complete catalogue document.

    :param document: Complete, unpaginated catalogue document.
    :return: The first 32 hexadecimal digits of the SHA-256 of its canonical JSON.
    """
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


@dataclass(slots=True)
class _AutomaticBatch:
    """Hold callback actions reserved for one response's post-send hook."""

    actions: list[_AutomaticCallback] = field(default_factory=list)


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
    return value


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

    All process state is in memory and is lost on restart. Callback transitions
    are never committed until a peer acknowledges a 2xx response, except the
    termination of an expired consumer's process.

    A process created with ``consumer_expires_at`` belongs to a party that can
    no longer authenticate from that time on, and so can no longer reach it.
    :meth:`terminate_expired` then terminates it as the provider: it stops the
    process and sends the consumer the termination message, and when that
    callback fails or is cancelled, the process is terminated locally all the
    same and recorded as out of sync. Finalized negotiations and their
    agreements stay, but their party can no longer use them. This relies on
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
        it is used as given, and no limit is applied to it. Without one, the
        provider builds a :class:`~httk.serve.http.webhook.PinnedHttpsJsonPoster`
        bounded by the ``callback_concurrency`` and
        ``callback_concurrency_per_host`` limits, which is closed (and
        replaced) when the last running application of
        :func:`~httk.serve.dsp.api.create_dsp_app` for this provider shuts down.
    :param uuid_factory: Optional source for provider and agreement identifiers.
        A provider process identifier it yields must be usable as one request
        path segment; otherwise the request that needs it fails with
        :class:`RuntimeError` before anything is stored.
    :param utc_clock: Optional UTC clock used for agreement timestamps and to
        decide which consumers have expired.
    :param expiry_sweep_interval: Positive time between two runs of
        :meth:`terminate_expired` in :meth:`sweep_expired`. Each run walks
        every process record under the state lock, so very short intervals
        cost CPU.
    :param limits: Partial :class:`~httk.serve.dsp.limits.DspLimits`; omitted
        keys keep their :data:`~httk.serve.dsp.limits.DEFAULT_DSP_LIMITS` values.
    :param allow_private_callback_addresses: Admit callback addresses whose
        host is a private, loopback or other rejected address literal,
        ``localhost`` or a numeric IPv4 shorthand, and let the default callback
        sender dial private addresses; for tests and closed networks only.
    :raises TypeError: If an argument has the wrong type, ``authenticator``
        lacks the authenticator interface, or a limit is not an ``int``.
    :raises ValueError: If not exactly one publication source is configured,
        ``store`` lacks the publication family, ``expiry_sweep_interval`` is
        not positive, or ``limits`` names an unknown limit or a non-positive value.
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
        limits: DspLimits | None = None,
        allow_private_callback_addresses: bool = False,
    ) -> None:
        if not isinstance(config, DspProviderConfig):
            raise TypeError("config must be a DspProviderConfig")
        resolved_limits = resolve_limits(limits, DEFAULT_DSP_LIMITS)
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
        self._inline_publications = inline
        self._state = DspState()
        self._limits = resolved_limits
        self._allow_private_callback_addresses = allow_private_callback_addresses
        self._default_sender: PinnedHttpsJsonPoster | None = None
        if callback_sender is None:
            self._default_sender = self._new_default_sender()
            callback_sender = self._default_sender
        self._sender: CallbackSender = callback_sender
        self._running_applications = 0
        self._uuid_factory = uuid_factory
        self._utc_clock = utc_clock if utc_clock is not None else lambda: datetime.now(UTC)
        self._automatic_tasks: set[asyncio.Task[None]] = set()
        self._expiry_sweep_seconds = expiry_sweep_interval.total_seconds()
        self._expiry_slots_by_loop: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None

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

    def _application_stopped(self) -> None:
        """Count one serving application less, closing the own poster after the last."""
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

    def _expiry_slots(self) -> asyncio.Semaphore:
        """Return the expiry delivery slots of the running event loop, created on first use there."""
        loop = asyncio.get_running_loop()
        if self._expiry_slots_by_loop is None or self._expiry_slots_by_loop[0] is not loop:
            self._expiry_slots_by_loop = (loop, asyncio.Semaphore(_EXPIRY_DELIVERIES))
        return self._expiry_slots_by_loop[1]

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
        need this seam: their automatic callbacks are managed immediately after
        the business method returns.

        :return: An empty response-local automatic callback holder.
        """
        return _AutomaticBatch()

    def has_automatic_actions(self, batch: _AutomaticBatch) -> bool:
        """Report whether a response-local holder has callbacks to release.

        :param batch: Holder returned by :meth:`automatic_batch`.
        :return: Whether the holder contains at least one action.
        """
        return bool(batch.actions)

    async def release_automatic(self, batch: _AutomaticBatch) -> None:
        """Start one response's automatic callbacks after its body was sent.

        :param batch: Holder returned by :meth:`automatic_batch`.
        """
        actions = tuple(batch.actions)
        batch.actions.clear()
        for action in actions:
            self._start_automatic(action)

    async def drain_automatic(self) -> None:
        """Wait until all provider-managed automatic callback tasks settle."""
        while self._automatic_tasks:
            await asyncio.gather(*tuple(self._automatic_tasks), return_exceptions=True)

    async def cancel_automatic(self) -> None:
        """Cancel and drain provider-managed automatic callbacks at shutdown."""
        tasks = tuple(self._automatic_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def terminate_expired(self) -> int:
        """Start terminating, as the provider, every open process of a consumer that has expired.

        A consumer has expired once the provider's clock reaches its
        ``consumer_expires_at``. Each such process that is not terminal and has
        no callback in flight is terminated with code ``authorization-expired``:
        a background callback reserves the termination, so the process can make
        no other transition, and then sends it, at most four at a time so that
        callbacks of live processes keep their capacity. A consumer request to
        a process whose termination waits for a slot answers ``400
        invalid-transition``. When the callback fails, or is cancelled at
        shutdown, the process is terminated locally all the same and its
        delivery is recorded as out of sync. A process skipped for a callback in
        flight is handled by a later run. Finalized negotiations are not
        touched. A process another transition settled first is logged at
        ``INFO``, a termination the consumer was not told of as a warning;
        :meth:`drain_automatic` waits for the started terminations.

        :return: Number of processes whose termination was started.
        :raises TypeError: If the provider's clock does not return an aware datetime.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        now = self._utc_clock()
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise TypeError("utc_clock must return an aware datetime")
        negotiations, transfers = await self._state.expired(now)
        for provider_pid in transfers:
            self._start_automatic(partial(self._terminate_expired_process, "transfer", provider_pid))
        for provider_pid in negotiations:
            self._start_automatic(partial(self._terminate_expired_process, "negotiation", provider_pid))
        return len(negotiations) + len(transfers)

    async def _terminate_expired_process(self, kind: ProcessKind, provider_pid: str) -> None:
        """Terminate one expired consumer's process, logging the expected outcomes at their level."""
        terminate = self._terminate_transfer if kind == "transfer" else self._terminate_negotiation
        try:
            await terminate(provider_pid, code=_EXPIRED_CODE, reason=_EXPIRED_REASON, abandon=True)
        except DspProtocolError as error:
            if error.code == "invalid-transition":
                _LOGGER.info("expired DSP %s process already settled: providerPid=%r", kind, provider_pid)
            elif error.code == "callback-failed":
                _LOGGER.warning(
                    "expired DSP %s process was terminated for expiry but the consumer was not notified "
                    "(out of sync): providerPid=%r",
                    kind,
                    provider_pid,
                )
            else:
                raise

    async def sweep_expired(self) -> None:
        """Run :meth:`terminate_expired` once every sweep interval until cancelled.

        A failing run is logged and the next run still takes place.

        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        while True:
            await asyncio.sleep(self._expiry_sweep_seconds)
            try:
                await self.terminate_expired()
            except Exception:
                _LOGGER.exception("terminating the processes of expired consumers failed")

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
        - the transfer's agreement is ``FINALIZED`` and its target is ``dataset_id``;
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
        agreement_with_state = await self._state.agreement(transfer.consumer, transfer.agreement_id)
        if agreement_with_state is None or agreement_with_state[1] != "FINALIZED":
            return None
        if agreement_with_state[0].target != dataset_id:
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

        :param message: Contract request message JSON.
        :param consumer: Authenticated party identifier.
        :param consumer_expires_at: Aware time from which ``consumer`` can no
            longer authenticate, or ``None`` if it never expires.
        :param _automatic_batch: Optional response-local holder used by the HTTP adapter.
        :return: Newly created DSP negotiation document.
        :raises httk.serve.dsp.models.DspProtocolError: If message validation fails.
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
        try:
            await self._state.create_negotiation(record)
        except ValueError as error:
            raise DspProtocolError(
                "negotiation", 400, "the process identifier is already in use", code="duplicate-process"
            ) from error
        if self.automatic_progression:
            self._queue_automatic(_automatic_batch, lambda: self.send_agreement(record.provider_pid))
        return serialize_negotiation(record)

    async def counter_request(self, provider_pid: str, message: dict[str, object], *, consumer: str) -> None:
        """Receive a consumer counter-request after a provider offer.

        :param provider_pid: Provider negotiation process identifier from the route.
        :param message: Consumer contract request message JSON.
        :param consumer: Authenticated party identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If the party owns no such
            process, or PIDs, policy, or the transition are invalid.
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
        await self._receive_negotiation(provider_pid, frozenset({"OFFERED"}), "REQUESTED")

    async def negotiation_event(self, provider_pid: str, message: dict[str, object], *, consumer: str) -> None:
        """Receive the only permitted consumer negotiation event, ``ACCEPTED``.

        :param provider_pid: Provider negotiation process identifier from the route.
        :param message: Contract-negotiation event message JSON.
        :param consumer: Authenticated party identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If the party owns no such
            process, or PIDs, event, or transition are invalid.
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
        await self._receive_negotiation(provider_pid, frozenset({"OFFERED"}), "ACCEPTED")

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
        is validated under the state lock before the process moves to
        ``VERIFIED``: its target must be a dataset that the live catalogue still
        offers (its ``assignee`` is ``consumer``, the process owner, by
        construction). Otherwise the process is left unchanged, no finalization
        is scheduled and the error is ``invalid-agreement``.

        :param provider_pid: Provider negotiation process identifier from the route.
        :param message: Agreement-verification message JSON.
        :param consumer: Authenticated party identifier.
        :param _automatic_batch: Optional response-local holder used by the HTTP adapter.
        :raises httk.serve.dsp.models.DspProtocolError: If the party owns no such
            process, or PIDs, state, the agreement, or finalization delivery are invalid.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        record = await self._owned_negotiation(provider_pid, consumer)
        verification = _message_object(message, "negotiation")
        _validate_common_message(verification, "ContractAgreementVerificationMessage", "negotiation")
        self._assert_process_pids(record.provider_pid, record.consumer_pid, provider_pid, verification, "negotiation")

        def valid_agreement(snapshot: NegotiationRecord) -> None:
            # Runs under the state lock once the transition is known to be valid, so
            # a wrong-state verification is an invalid transition whatever the
            # catalogue holds. Only AGREED is accepted, which always carries the
            # agreement this party negotiated; the ``None`` test only narrows the type.
            agreement = snapshot.agreement
            if agreement is None or self._served_dataset(agreement.target) is None:
                raise DspProtocolError(
                    "negotiation",
                    400,
                    "the agreement cannot be validated",
                    code="invalid-agreement",
                    provider_pid=snapshot.provider_pid,
                    consumer_pid=snapshot.consumer_pid,
                )

        await self._receive_negotiation(provider_pid, frozenset({"AGREED"}), "VERIFIED", check=valid_agreement)
        if self.automatic_progression:
            self._queue_automatic(_automatic_batch, lambda: self.finalize_negotiation(provider_pid))

    async def receive_negotiation_termination(
        self, provider_pid: str, message: dict[str, object], *, consumer: str
    ) -> None:
        """Receive consumer termination of a nonterminal negotiation.

        :param provider_pid: Provider negotiation process identifier from the route.
        :param message: Negotiation-termination message JSON.
        :param consumer: Authenticated party identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If the party owns no such
            process, or PIDs or the transition are invalid.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        record = await self._owned_negotiation(provider_pid, consumer)
        termination = _message_object(message, "negotiation")
        _validate_common_message(termination, "ContractNegotiationTerminationMessage", "negotiation")
        self._assert_process_pids(record.provider_pid, record.consumer_pid, provider_pid, termination, "negotiation")
        await self._receive_negotiation(
            provider_pid,
            frozenset({"REQUESTED", "OFFERED", "ACCEPTED", "AGREED", "VERIFIED"}),
            "TERMINATED",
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
        finalized and its target a catalogue dataset offered in the requested
        format. Other parties' consumer process IDs are never considered.

        With automatic progression, an identical repeated request also gets the
        provider's start, which the consumer may have lost: a transfer still
        ``REQUESTED`` is started, and a ``STARTED`` one gets its start message
        again, built as by :meth:`start_transfer` (DSP 2025-1 transfer request
        idempotency); for a protected dataset it carries a new data credential,
        which replaces the previous one once the consumer acknowledges it. That
        repeated start is not a transition: a consumer that refuses it or
        cannot be reached leaves the transfer ``STARTED``, in sync and with its
        previous credential, and the failure is only logged at ``INFO``. A repeated request for a transfer that
        is out of sync, ``SUSPENDED``, ``COMPLETED`` or ``TERMINATED`` is only
        answered with the transfer's current state, and nothing is sent.

        :param message: Transfer request message JSON.
        :param consumer: Authenticated party identifier.
        :param consumer_expires_at: Aware time from which ``consumer`` can no
            longer authenticate, or ``None`` if it never expires; recorded on a
            new transfer only.
        :param _automatic_batch: Optional response-local holder used by the HTTP adapter.
        :return: Newly created or idempotently recovered transfer-process document.
        :raises httk.serve.dsp.models.DspProtocolError: If the party has no such
            agreement, or request validation or callback delivery fails.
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
        agreement_with_state = await self._state.agreement(consumer, agreement_id)
        if agreement_with_state is None:
            raise process_not_found("transfer")
        agreement, agreement_state = agreement_with_state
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
            if agreement_state != "FINALIZED" or publication is None:
                raise DspProtocolError(
                    "transfer",
                    400,
                    "a finalized agreement for a catalogue dataset is required",
                    code="invalid-agreement",
                )
            transfer_format = publication.distribution.format
            if requested_format != transfer_format:
                raise DspProtocolError("transfer", 400, "transfer format is not supported", code="unsupported-format")
            try:
                stored, created = await self._state.get_or_create_transfer_for_consumer(
                    consumer,
                    consumer_pid,
                    lambda: TransferRecord(
                        provider_pid=self._new_provider_pid(),
                        consumer_pid=consumer_pid,
                        callback_address=callback,
                        agreement_id=agreement_id,
                        format=transfer_format,
                        state="REQUESTED",
                        consumer=consumer,
                        consumer_expires_at=consumer_expires_at,
                    ),
                )
            except ValueError as error:
                raise DspProtocolError(
                    "transfer", 400, "the process identifier is already in use", code="duplicate-process"
                ) from error
        else:
            created = False
        if not created:
            if (
                stored.callback_address != callback
                or stored.agreement_id != agreement_id
                or stored.format != requested_format
            ):
                raise DspProtocolError(
                    "transfer", 400, "consumerPid is already used by a conflicting transfer", code="duplicate-process"
                )
            if self.automatic_progression and not stored.delivery.out_of_sync:
                if stored.state == "REQUESTED":
                    self._queue_automatic(_automatic_batch, lambda: self.start_transfer(stored.provider_pid))
                elif stored.state == "STARTED":
                    self._queue_automatic(
                        _automatic_batch,
                        lambda: self._repeat_start(stored.provider_pid),
                    )
            return serialize_transfer(stored)
        if self.automatic_progression:
            self._queue_automatic(_automatic_batch, lambda: self.start_transfer(stored.provider_pid))
        return serialize_transfer(stored)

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
            process, or PIDs, the transition or the agreement's dataset are invalid.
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
        agreement_with_state = await self._state.agreement(record.consumer, record.agreement_id)
        if agreement_with_state is None:
            raise process_not_found("transfer")

        def live_transfer(snapshot: TransferRecord) -> None:
            # Runs under the state lock once the transition is known to be valid.
            self._live_publication(*agreement_with_state, snapshot)

        await self._receive_transfer(provider_pid, frozenset({"SUSPENDED"}), "STARTED", check=live_transfer)

    async def receive_transfer_suspension(
        self, provider_pid: str, message: dict[str, object], *, consumer: str
    ) -> None:
        """Receive consumer suspension of a started transfer.

        :param provider_pid: Provider transfer-process identifier from the route.
        :param message: Transfer-suspension message JSON.
        :param consumer: Authenticated party identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If the party owns no such
            process, or PIDs or the transition are invalid.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        record = await self._owned_transfer(provider_pid, consumer)
        suspension = _message_object(message, "transfer")
        _validate_common_message(suspension, "TransferSuspensionMessage", "transfer")
        self._assert_process_pids(record.provider_pid, record.consumer_pid, provider_pid, suspension, "transfer")
        await self._receive_transfer(provider_pid, frozenset({"STARTED"}), "SUSPENDED")

    async def receive_transfer_completion(
        self, provider_pid: str, message: dict[str, object], *, consumer: str
    ) -> None:
        """Receive consumer completion of a started transfer.

        :param provider_pid: Provider transfer-process identifier from the route.
        :param message: Transfer-completion message JSON.
        :param consumer: Authenticated party identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If the party owns no such
            process, or PIDs or the transition are invalid.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        record = await self._owned_transfer(provider_pid, consumer)
        completion = _message_object(message, "transfer")
        _validate_common_message(completion, "TransferCompletionMessage", "transfer")
        self._assert_process_pids(record.provider_pid, record.consumer_pid, provider_pid, completion, "transfer")
        await self._receive_transfer(provider_pid, frozenset({"STARTED"}), "COMPLETED")

    async def receive_transfer_termination(
        self, provider_pid: str, message: dict[str, object], *, consumer: str
    ) -> None:
        """Receive consumer termination of a nonterminal transfer.

        :param provider_pid: Provider transfer-process identifier from the route.
        :param message: Transfer-termination message JSON.
        :param consumer: Authenticated party identifier.
        :raises httk.serve.dsp.models.DspProtocolError: If the party owns no such
            process, or PIDs or the transition are invalid.
        :raises RuntimeError: If the provider has no authenticator.
        """
        self._require_authenticator()
        record = await self._owned_transfer(provider_pid, consumer)
        termination = _message_object(message, "transfer")
        _validate_common_message(termination, "TransferTerminationMessage", "transfer")
        self._assert_process_pids(record.provider_pid, record.consumer_pid, provider_pid, termination, "transfer")
        await self._receive_transfer(provider_pid, frozenset({"REQUESTED", "STARTED", "SUSPENDED"}), "TERMINATED")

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
        record = await self._negotiation(provider_pid)
        target = record.policy.get("target")
        if record.state in {"REQUESTED", "ACCEPTED"} and (
            not isinstance(target, str) or self._served_dataset(target) is None
        ):
            reason = "the offered dataset is no longer offered by this provider"
            try:
                await self.terminate_negotiation(provider_pid, code="invalid-offer", reason=reason)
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
        await self._send_negotiation(
            provider_pid,
            expected_states=frozenset({"VERIFIED"}),
            target_state="FINALIZED",
            path_part="events",
            transition="finalized",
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

    async def _terminate_negotiation(self, provider_pid: str, *, code: str, reason: str, abandon: bool) -> None:
        """Send provider termination; with ``abandon``, terminate locally when delivery fails."""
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

    async def _repeat_start(self, provider_pid: str) -> None:
        """Send a started transfer's start again; that it is not sent is an expected outcome, logged at ``INFO``."""
        try:
            await self._start_transfer(provider_pid, repeat=True)
        except DspProtocolError as error:
            _LOGGER.info(
                "repeated DSP transfer start was not sent or not acknowledged: code=%r providerPid=%r consumerPid=%r",
                error.code,
                error.provider_pid,
                error.consumer_pid,
            )

    async def _start_transfer(self, provider_pid: str, *, repeat: bool = False) -> None:
        """Send a start; with ``repeat``, send a started transfer's start again for a replayed request.

        A repeated start is not a transition: when it is not delivered, for
        whatever reason, the transfer stays ``STARTED`` and in sync, and its
        previous data credential stays valid.
        """
        transfer = await self._transfer(provider_pid)
        agreement_with_state = await self._state.agreement(transfer.consumer, transfer.agreement_id)
        if agreement_with_state is None:
            raise process_not_found("transfer")
        publication = self._live_publication(*agreement_with_state, transfer)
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
        await self._send_transfer(
            provider_pid,
            expected_states=frozenset({"STARTED"}) if repeat else frozenset({"REQUESTED", "SUSPENDED"}),
            target_state="STARTED",
            path_part="start",
            transition="start",
            data_credential_sha256=credential_sha256,
            repeat=repeat,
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

    async def _terminate_transfer(self, provider_pid: str, *, code: str, reason: str, abandon: bool) -> None:
        """Send provider termination; with ``abandon``, terminate locally when delivery fails."""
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
    ) -> None:
        """Reserve, deliver, and conditionally commit one negotiation callback.

        With ``abandon``, delivery waits for one of the expiry slots, and a failed
        delivery still enters ``target_state``, out of sync. A cancelled delivery,
        or any other failure between reservation and acknowledgement, is
        recorded as failed, so that the reservation never outlives it.
        """
        try:
            record, token = await self._state.reserve_negotiation(
                provider_pid,
                expected_states=expected_states,
                transition=transition,
            )
        except KeyError as error:
            raise process_not_found("negotiation") from error
        except TransitionRejected as error:
            raise self._transition_error("negotiation", provider_pid, error) from error
        try:
            async with self._expiry_slots() if abandon else nullcontext():
                await deliver_with_retries(
                    self._sender,
                    callback_url(
                        record.callback_address, f"/negotiations/{quote(record.consumer_pid, safe='')}/{path_part}"
                    ),
                    build(record),
                )
        except asyncio.CancelledError:
            await self._state.fail_negotiation(
                provider_pid,
                token,
                detail="callback delivery was cancelled",
                retries=0,
                state=target_state if abandon else None,
            )
            raise
        except CallbackTransportError as error:
            await self._state.fail_negotiation(
                provider_pid, token, detail=error.detail, retries=2, state=target_state if abandon else None
            )
            if not termination:
                try:
                    await self.terminate_negotiation(provider_pid, code="callback-failed", reason=error.detail)
                except (DspProtocolError, DspTransitionSuperseded):
                    pass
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
                state=target_state if abandon else None,
            )
            raise
        if not await self._state.commit_negotiation(provider_pid, token, state=target_state, agreement=agreement):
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
    ) -> None:
        """Reserve, deliver, and conditionally commit one transfer callback.

        With ``abandon``, delivery waits for one of the expiry slots, and a failed
        delivery still enters ``target_state``, out of sync. A cancelled delivery,
        or any other failure between reservation and acknowledgement, is
        recorded as failed, so that the reservation never outlives it, and a
        data credential it carries is no longer accepted. With ``repeat`` the
        callback is no transition: any failure only releases the reservation,
        leaving state and delivery health as they were, and nothing is terminated.
        """

        async def failed(detail: str, retries: int) -> None:
            if repeat:
                await self._state.release_transfer(provider_pid, token)
            else:
                await self._state.fail_transfer(
                    provider_pid, token, detail=detail, retries=retries, state=target_state if abandon else None
                )

        try:
            record, token = await self._state.reserve_transfer(
                provider_pid,
                expected_states=expected_states,
                transition=transition,
                data_credential_sha256=data_credential_sha256,
            )
        except KeyError as error:
            raise process_not_found("transfer") from error
        except TransitionRejected as error:
            raise self._transition_error("transfer", provider_pid, error) from error
        try:
            async with self._expiry_slots() if abandon else nullcontext():
                await deliver_with_retries(
                    self._sender,
                    callback_url(
                        record.callback_address, f"/transfers/{quote(record.consumer_pid, safe='')}/{path_part}"
                    ),
                    build(record),
                )
        except asyncio.CancelledError:
            await failed("callback delivery was cancelled", 0)
            raise
        except CallbackTransportError as error:
            await failed(error.detail, 2)
            if not termination and not repeat:
                try:
                    await self.terminate_transfer(provider_pid, code="callback-failed", reason=error.detail)
                except (DspProtocolError, DspTransitionSuperseded):
                    pass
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
        if not await self._state.commit_transfer(provider_pid, token, state=target_state):
            raise DspTransitionSuperseded("callback transition was superseded")

    def _queue_automatic(self, batch: _AutomaticBatch | None, action: _AutomaticCallback) -> None:
        """Queue an automatic callback for one response or manage it directly."""
        if batch is None:
            self._start_automatic(action)
        else:
            batch.actions.append(action)

    def _start_automatic(self, action: _AutomaticCallback) -> None:
        """Create one tracked callback task after its initiating handler returns."""
        task = asyncio.create_task(self._run_automatic(action()))
        self._automatic_tasks.add(task)
        task.add_done_callback(self._automatic_tasks.discard)

    async def _run_automatic(self, callback: Awaitable[None]) -> None:
        """Consume expected callback failures after delivery state has been recorded."""
        try:
            await callback
        except asyncio.CancelledError:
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

    def _live_publication(
        self, agreement: AgreementRecord, agreement_state: str, transfer: TransferRecord
    ) -> DatasetProfile:
        """Return the served dataset a transfer may still pull, read from the live catalogue.

        :param agreement: Agreement authorizing the transfer.
        :param agreement_state: Current state of the agreement's negotiation.
        :param transfer: Transfer to be started or resumed.
        :return: The live dataset publication of the agreement's target.
        :raises httk.serve.dsp.models.DspProtocolError: ``invalid-agreement`` unless
            the agreement is finalized and its dataset is served here in the transfer's format.
        """
        publication = self._served_dataset(agreement.target)
        if agreement_state != "FINALIZED" or publication is None or publication.distribution.format != transfer.format:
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

    async def _receive_negotiation(
        self,
        provider_pid: str,
        expected_states: frozenset[str],
        state: str,
        *,
        check: Callable[[NegotiationRecord], None] | None = None,
    ) -> None:
        """Atomically accept an inbound negotiation transition."""
        try:
            await self._state.receive_negotiation(
                provider_pid, expected_states=expected_states, state=state, check=check
            )
        except KeyError as error:
            raise process_not_found("negotiation") from error
        except TransitionRejected as error:
            raise self._transition_error("negotiation", provider_pid, error) from error

    async def _receive_transfer(
        self,
        provider_pid: str,
        expected_states: frozenset[str],
        state: str,
        *,
        check: Callable[[TransferRecord], None] | None = None,
    ) -> None:
        """Atomically accept an inbound transfer transition."""
        try:
            await self._state.receive_transfer(provider_pid, expected_states=expected_states, state=state, check=check)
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
