"""Immutable records and protocol errors for the Data Space Protocol provider."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields
from datetime import datetime
from typing import Literal

from httk.core import Dataset

from ..jsondata import FrozenJsonValue, JsonScalar, JsonValue, freeze_json, thaw_json

type ErrorKind = Literal["catalog", "negotiation", "transfer"]

DSP_CONTEXT = "https://w3id.org/dspace/2025/1/context.jsonld"
"""Protected official DSP JSON-LD context required by the 2025-1 schemas."""


@dataclass(frozen=True, slots=True)
class DeliveryStatus:
    """Describe delivery health without claiming an unacknowledged DSP transition.

    :param last_error: Most recent callback failure, if any.
    :param retry_count: Number of delivery attempts made for the last callback.
    :param out_of_sync: Whether the remote peer may not have the acknowledged local state.
    """

    last_error: str | None = None
    retry_count: int = 0
    out_of_sync: bool = False


@dataclass(frozen=True, slots=True)
class OfferProfile:
    """Describe the one static, unconditional offer exposed by the provider.

    :param id: Stable offer identifier.
    :param target: Dataset identifier to which a message offer must refer.
    """

    id: str
    target: str


@dataclass(frozen=True, slots=True)
class DataServiceProfile:
    """Describe the single service through which the dataset is delivered.

    :param id: Stable data-service identifier.
    :param title: Human-readable service title.
    :param endpoint_url: HTTPS endpoint used for data delivery.
    """

    id: str
    title: str
    endpoint_url: str
    conforms_to: tuple[str, ...]
    serves_dataset_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DcatDataServiceProfile:
    """Describe a public API included only in the owned DCAT projection.

    :param id: Stable service identifier.
    :param title: Human-readable service title.
    :param endpoint_url: Public HTTPS API endpoint.
    :param conforms_to: Technical standards implemented by the service.
    :param serves_dataset_ids: Catalogue dataset identifiers served by the API.
    :param endpoint_description: Optional IRI describing the API interface.
    """

    id: str
    title: str
    endpoint_url: str
    conforms_to: tuple[str, ...]
    serves_dataset_ids: tuple[str, ...]
    endpoint_description: str | None


@dataclass(frozen=True, slots=True)
class DistributionProfile:
    """Describe the one pull distribution for the provider dataset.

    :param id: Stable distribution identifier.
    :param format: DSP transfer format advertised for the distribution.
    :param file_format: EU file-type IRI serialized as ``dct:format``.
    :param media_type: IANA media-type IRI serialized as ``dcat:mediaType``.
    :param access_url: HTTPS URL from which data are pulled.
    :param data_service: Embedded access service: the provider's own DSP
        service, or a published catalogue service for a DSP connector elsewhere
        that holds the dataset.
    :param download_url: Required keyword: the direct download URL, or
        ``None`` for a distribution obtained only through a transfer, at this
        provider (whose own data plane serves ``access_url`` to the transfer's
        credential) or at the connector of ``data_service``.
    :param byte_size: Optional publisher-supplied size in bytes.
    :param sha256: Optional publisher-supplied lowercase hexadecimal SHA-256 checksum.
    :param license: Absolute IRI of the distribution's licence, if one is stated.
    """

    id: str
    format: str
    file_format: str
    media_type: str
    access_url: str
    data_service: DataServiceProfile | DcatDataServiceProfile
    download_url: str | None = field(kw_only=True)
    byte_size: int | None = None
    sha256: str | None = None
    license: str | None = None


@dataclass(frozen=True, slots=True)
class DatasetProfile:
    """Group one dataset with its DSP offer, distribution, and data address.

    :param dataset: Protocol-neutral dataset metadata.
    :param offer: Unconditional ODRL use offer for this dataset.
    :param distribution: Pull distribution advertised for this dataset.
    :param data_service: Service embedded in the distribution.
    :param data_address: Immutable pull address returned for authorized transfers.
    """

    dataset: Dataset
    offer: OfferProfile
    distribution: DistributionProfile
    data_service: DataServiceProfile | DcatDataServiceProfile
    data_address: Mapping[str, FrozenJsonValue]


@dataclass(frozen=True, slots=True)
class CatalogueProfile:
    """Describe the immutable multi-dataset catalogue served by this provider.

    :param id: Stable catalogue identifier.
    :param title: Human-readable catalogue title.
    :param description: Human-readable catalogue description.
    :param participant_id: Provider participant identifier.
    :param dcat_ap_profile: Configured minimal DCAT-AP profile IRI.
    :param data_service: The provider's own DSP access service.
    :param datasets: Dataset publication profiles in stable declaration order.
    :param dcat_data_services: Additional public APIs for the DCAT projection.
    """

    id: str
    title: str
    description: str
    participant_id: str
    dcat_ap_profile: str
    data_service: DataServiceProfile
    datasets: tuple[DatasetProfile, ...]
    dcat_data_services: tuple[DcatDataServiceProfile, ...]


def _thawed_policy_reduce[R: AgreementRecord | NegotiationRecord](
    record: R,
) -> tuple[Callable[..., R], tuple[type[R], JsonValue, dict[str, object]]]:
    """Return the pickling reduction of a record holding frozen policy JSON, with the policy thawed."""
    values = {item.name: getattr(record, item.name) for item in fields(record) if item.name != "policy"}
    return _unpickle_with_policy, (type(record), thaw_json(record.policy), values)


def _unpickle_with_policy[R](cls: Callable[..., R], policy: JsonValue, values: dict[str, object]) -> R:
    """Rebuild a pickled record from its other field values, freezing its thawed policy again."""
    frozen = freeze_json(policy)
    if not isinstance(frozen, Mapping):
        raise TypeError("a record policy must be a JSON object")
    return cls(policy=frozen, **values)


@dataclass(frozen=True, slots=True)
class AgreementRecord:
    """Record the provider-created agreement associated with a negotiation.

    :param id: Unique agreement identifier in ``urn:uuid:`` form.
    :param policy: Immutable agreement policy JSON.
    :param target: Dataset identifier covered by the agreement.
    :param assigner: Provider participant identifier.
    :param assignee: Authenticated identifier of the consumer party that
        negotiated the agreement.
    :param timestamp: UTC XML Schema date-time at which the agreement was created.
    """

    id: str
    policy: Mapping[str, FrozenJsonValue]
    target: str
    assigner: str
    assignee: str
    timestamp: str

    def __reduce__(self) -> tuple[object, ...]:
        """Pickle with the policy thawed; unpickling freezes it again."""
        return _thawed_policy_reduce(self)


@dataclass(frozen=True, slots=True)
class NegotiationRecord:
    """Record an in-memory contract negotiation and its acknowledged state.

    :param provider_pid: Provider process identifier.
    :param consumer_pid: Consumer process identifier.
    :param callback_address: Consumer callback base URL.
    :param state: Last state acknowledged by both protocol processing and callback delivery.
    :param policy: Immutable message offer accepted for the negotiation.
    :param consumer: Authenticated identifier of the party that requested the
        negotiation and owns it.
    :param consumer_expires_at: Aware time from which ``consumer`` can no longer
        authenticate, or ``None`` if it never expires.
    :param agreement: Created agreement after an agreement callback is acknowledged.
    :param pending_transition: Reserved transition token, if a callback is currently in flight.
    :param delivery: Local delivery health for the latest callback.
    :param terminal_at: Time, by the provider's clock, at which the negotiation
        became ``FINALIZED`` or ``TERMINATED``; ``None`` while it is not terminal.
    :param claim: Claim token of the provider worker that owes the
        negotiation's next automatic step, if one does; never set while terminal.
    :param finalization_attempted: Whether a ``FINALIZED`` callback was ever
        reserved: from then on the agreement binds the provider until the
        negotiation is terminated.
    :param agreement_durable: Whether the agreement may have been written to
        the provider's agreement store: set with ``finalization_attempted``
        when the provider stores agreements and ``consumer`` never expires.
    :param void_due: Whether the negotiation was terminated with
        ``agreement_durable`` set and the void of its stored agreement is not
        yet written.
    """

    provider_pid: str
    consumer_pid: str
    callback_address: str
    state: str
    policy: Mapping[str, FrozenJsonValue]
    consumer: str
    consumer_expires_at: datetime | None
    agreement: AgreementRecord | None = None
    pending_transition: str | None = None
    delivery: DeliveryStatus = field(default_factory=DeliveryStatus)
    terminal_at: datetime | None = None
    claim: str | None = None
    finalization_attempted: bool = False
    agreement_durable: bool = False
    void_due: bool = False

    def __reduce__(self) -> tuple[object, ...]:
        """Pickle with the policy thawed; unpickling freezes it again."""
        return _thawed_policy_reduce(self)


@dataclass(frozen=True, slots=True)
class TransferRecord:
    """Record an in-memory transfer process and its acknowledged state.

    :param provider_pid: Provider transfer-process identifier.
    :param consumer_pid: Consumer transfer-process identifier.
    :param callback_address: Consumer callback base URL.
    :param agreement_id: Finalized agreement authorizing this transfer.
    :param format: Requested transfer format.
    :param state: Last state acknowledged by both protocol processing and callback delivery.
    :param consumer: Authenticated identifier of the party that requested the
        transfer and owns it, the ``assignee`` of its agreement.
    :param consumer_expires_at: Aware time from which ``consumer`` can no longer
        authenticate, or ``None`` if it never expires.
    :param data_credential_sha256: SHA-256 hex digest of the data credential
        of the latest acknowledged provider start of a transfer of a protected
        dataset, or ``None``; credentials themselves are never stored.
    :param pending_data_credential_sha256: SHA-256 hex digest of the data
        credential carried by a provider start still being delivered, or ``None``.
    :param data_credential_reservation: Reservation token of that start, or ``None``.
    :param pending_transition: Reserved transition token, if a callback is currently in flight.
    :param delivery: Local delivery health for the latest callback.
    :param terminal_at: Time, by the provider's clock, at which the transfer
        became ``COMPLETED`` or ``TERMINATED``; ``None`` while it is not terminal.
    :param claim: Claim token of the provider worker that owes the
        transfer's next automatic step, if one does; never set while terminal.
    """

    provider_pid: str
    consumer_pid: str
    callback_address: str
    agreement_id: str
    format: str
    state: str
    consumer: str
    consumer_expires_at: datetime | None
    data_credential_sha256: str | None = None
    pending_data_credential_sha256: str | None = None
    data_credential_reservation: str | None = None
    pending_transition: str | None = None
    delivery: DeliveryStatus = field(default_factory=DeliveryStatus)
    terminal_at: datetime | None = None
    claim: str | None = None


class DspProtocolError(Exception):
    """Represent a protocol failure that an HTTP adapter can serialize directly.

    :param kind: DSP area whose official error document must be emitted.
    :param status_code: HTTP status suitable for the adapter response.
    :param detail: Safe human-readable failure detail.
    :param code: Optional machine-readable DSP error code.
    :param provider_pid: Provider process identifier, when one is known.
    :param consumer_pid: Consumer process identifier, when one is known.
    """

    def __init__(
        self,
        kind: ErrorKind,
        status_code: int,
        detail: str,
        *,
        code: str | None = None,
        provider_pid: str | None = None,
        consumer_pid: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.kind: ErrorKind = kind
        self.status_code = status_code
        self.detail = detail
        self.code = code
        self.provider_pid = provider_pid
        self.consumer_pid = consumer_pid

    def as_document(self) -> dict[str, JsonValue]:
        """Serialize this failure as the official DSP JSON error document.

        :return: Error document for the exception's DSP area.
        """
        return error_document(
            self.kind,
            self.detail,
            code=self.code,
            provider_pid=self.provider_pid,
            consumer_pid=self.consumer_pid,
        )


def error_document(
    kind: ErrorKind,
    reason: str,
    *,
    code: str | None = None,
    provider_pid: str | None = None,
    consumer_pid: str | None = None,
) -> dict[str, JsonValue]:
    """Build the official DSP JSON error document of one area.

    :param kind: DSP area whose error document is built.
    :param reason: Safe human-readable failure reason.
    :param code: Optional machine-readable DSP error code.
    :param provider_pid: Provider process identifier, when one is included.
    :param consumer_pid: Consumer process identifier, when one is included.
    :return: Fresh error document.
    """
    type_name = {
        "catalog": "CatalogError",
        "negotiation": "ContractNegotiationError",
        "transfer": "TransferError",
    }[kind]
    document: dict[str, JsonValue] = {
        "@context": [DSP_CONTEXT],
        "@type": type_name,
        "reason": [reason],
    }
    if code is not None:
        document["code"] = code
    if provider_pid is not None:
        document["providerPid"] = provider_pid
    if consumer_pid is not None:
        document["consumerPid"] = consumer_pid
    return document


class DspTransitionSuperseded(RuntimeError):
    """Report that a callback was delivered but a concurrent transition won the commit.

    This is not a protocol error: by the time it is raised the peer callback has
    already been delivered successfully, and only the local commit lost a race
    with a concurrent state transition. There is nothing to report on the wire
    and no HTTP status to carry, so it deliberately does not subclass
    :class:`DspProtocolError`.
    """


__all__ = [
    "AgreementRecord",
    "CatalogueProfile",
    "DataServiceProfile",
    "DatasetProfile",
    "DcatDataServiceProfile",
    "DeliveryStatus",
    "DistributionProfile",
    "DspProtocolError",
    "DspTransitionSuperseded",
    "ErrorKind",
    "FrozenJsonValue",
    "JsonScalar",
    "JsonValue",
    "NegotiationRecord",
    "OfferProfile",
    "TransferRecord",
    "error_document",
    "freeze_json",
    "thaw_json",
]
