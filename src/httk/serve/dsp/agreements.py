"""Durable records of the finalized DSP agreements a provider keeps in an httk store."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, ClassVar, Self

from httk.core import Indexed, StorageInfo

from httk.serve.http.identifiers import xsd_utc_timestamp

from .models import AgreementRecord, NegotiationRecord, freeze_json, thaw_json


def _canonical_json(value: object) -> str:
    """Render JSON as canonical text: sorted keys, no whitespace, unescaped Unicode."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


@dataclass(frozen=True)
class DspAgreementRecord:
    """Store one agreement a DSP provider finalized, or the void of one whose negotiation was terminated.

    Every row of one agreement carries the same agreement fields and differs
    only in ``void``. The agreement is valid while a row for it exists and none
    is void.

    :param agreement_id: Agreement identifier, shared by the agreement's rows.
    :param policy_json: The agreement's policy as canonical JSON text: sorted
        keys, no insignificant whitespace, unescaped Unicode.
    :param target: Dataset identifier covered by the agreement.
    :param assigner: Provider participant identifier.
    :param assignee: Authenticated identifier of the consumer party that
        negotiated the agreement.
    :param timestamp: Aware time at which the agreement was created, normalized to UTC.
    :param provider_pid: Provider process identifier of the negotiation.
    :param consumer_pid: Consumer process identifier of the negotiation.
    :param void: Whether this row voids the agreement.
    :raises TypeError: If a field has the wrong type.
    :raises ValueError: If a text field is empty, ``policy_json`` is not the
        canonical JSON text of an object, or ``timestamp`` is naive.
    """

    __httk_storage__: ClassVar[StorageInfo] = StorageInfo(
        storage_name="serve_dsp_agreement",
        identity_name="serve_dsp_agreement",
    )

    agreement_id: Annotated[str, Indexed()]
    policy_json: str
    target: str
    assigner: str
    assignee: str
    timestamp: datetime
    provider_pid: str
    consumer_pid: str
    void: bool = False

    def __post_init__(self) -> None:
        for name in ("agreement_id", "policy_json", "target", "assigner", "assignee", "provider_pid", "consumer_pid"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise TypeError(f"{name} must be a string")
            if not value:
                raise ValueError(f"{name} must not be empty")
        try:
            policy = json.loads(self.policy_json)
        except ValueError as error:
            raise ValueError("policy_json must be JSON text") from error
        if not isinstance(policy, dict) or _canonical_json(policy) != self.policy_json:
            raise ValueError("policy_json must be the canonical JSON text of an object")
        if not isinstance(self.timestamp, datetime):
            raise TypeError("timestamp must be a datetime")
        if self.timestamp.utcoffset() is None:
            raise ValueError("timestamp must be an aware datetime")
        object.__setattr__(self, "timestamp", self.timestamp.astimezone(UTC))
        if not isinstance(self.void, bool):
            raise TypeError("void must be a bool")


class DspAgreementEntry:
    """Non-OPTIMADE logical family for the durable records of finalized DSP agreements."""

    type = "dsp-agreements"
    definition_id = None

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        raise TypeError("DspAgreementEntry is a logical entry family; store DspAgreementRecord directly")


def _agreement_row(agreement: AgreementRecord, negotiation: NegotiationRecord, *, void: bool) -> DspAgreementRecord:
    """Build the store row of a negotiation's agreement, or of its void."""
    return DspAgreementRecord(
        agreement_id=agreement.id,
        policy_json=_canonical_json(thaw_json(agreement.policy)),
        target=agreement.target,
        assigner=agreement.assigner,
        assignee=agreement.assignee,
        timestamp=datetime.fromisoformat(agreement.timestamp),
        provider_pid=negotiation.provider_pid,
        consumer_pid=negotiation.consumer_pid,
        void=void,
    )


def _stored_agreement(row: DspAgreementRecord) -> AgreementRecord:
    """Rebuild the agreement a store row records."""
    policy = freeze_json(json.loads(row.policy_json))
    if not isinstance(policy, Mapping):
        raise TypeError("a stored agreement policy must be a JSON object")
    return AgreementRecord(
        id=row.agreement_id,
        policy=policy,
        target=row.target,
        assigner=row.assigner,
        assignee=row.assignee,
        timestamp=xsd_utc_timestamp(row.timestamp),
    )


def _agreement_rows(store: Any, agreement_id: str) -> tuple[DspAgreementRecord, ...]:
    """Return the latest revision of every row of one agreement in ``store``; blocking."""
    searcher = store.searcher(only_latest=True)
    row = searcher.variable(DspAgreementRecord)
    searcher.add(row.agreement_id == agreement_id)
    return tuple(result.row for result in searcher.results(row=row))


__all__ = ["DspAgreementEntry", "DspAgreementRecord"]
