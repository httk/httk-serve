"""Validated configuration and durable publication records for DSP serving."""

import re
from collections.abc import Mapping
from dataclasses import MISSING, dataclass, fields
from typing import Any, ClassVar, Self
from urllib.parse import urlsplit

from httk.core import Dataset, DatasetDistribution, DatasetRecord, Service, ServiceRecord, StorageInfo
from httk.core.validation.iris import is_absolute_iri, is_https_url

from .models import DSP_CONTEXT

DSP_VERSION = "2025-1"
"""Implemented Data Space Protocol version."""

HTTP_ENDPOINT_TYPE = "https://w3id.org/idsa/v4.1/HTTP"
"""Official DSP endpoint type used by HTTPS-pull data addresses."""

DSP_2025_1_SPECIFICATION = "https://eclipse-dataspace-protocol-base.github.io/DataspaceProtocol/2025-1-err1/"
DSP_2025_1_SPECIFICATIONS = (
    "https://eclipse-dataspace-protocol-base.github.io/DataspaceProtocol/2025-1/",
    DSP_2025_1_SPECIFICATION,
    "https://eclipse-dataspace-protocol-base.github.io/DataspaceProtocol/2025-1-err2/",
)
"""DSP 2025-1 specification IRIs, any of which a connector holding a catalogue dataset must conform to."""
DCAT_AP_3_0_1_PROFILE = "https://semiceu.github.io/DCAT-AP/releases/3.0.1/"
DSP_MINIMAL_PROFILE = "https://schemas.httk.org/profiles/dsp/2025-1/minimal"
DCAT_AP_MINIMAL_PROFILE = "https://schemas.httk.org/profiles/dcat-ap/3.0.1/minimal"
DCAT_AP_MINIMAL_CONTENT_NEGOTIATION = f"{DSP_MINIMAL_PROFILE}#dcat-ap-content-negotiation"

EU_FILE_TYPE_CSV = "http://publications.europa.eu/resource/authority/file-type/CSV"
EU_FILE_TYPE_JSON = "http://publications.europa.eu/resource/authority/file-type/JSON"
IANA_MEDIA_TYPE_CSV = "https://www.iana.org/assignments/media-types/text/csv"
IANA_MEDIA_TYPE_JSON = "https://www.iana.org/assignments/media-types/application/json"
SPDX_SHA256 = "https://spdx.org/rdf/terms#checksumAlgorithm_sha256"

_IANA_MEDIA_TYPES = "https://www.iana.org/assignments/media-types/"
_RESTRICTED_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}", re.ASCII)


def _iana_media_type(iri: str) -> str | None:
    """Return the ``<type>/<subtype>`` media type an IANA media-type IRI names, if it names one."""
    if not iri.startswith(_IANA_MEDIA_TYPES):
        return None
    parts = iri[len(_IANA_MEDIA_TYPES) :].split("/")
    if len(parts) != 2 or not all(_RESTRICTED_NAME.fullmatch(part) for part in parts):
        return None
    return "/".join(parts)


def _nonempty(field_name: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


def _absolute_iri(field_name: str, value: object) -> str:
    text = _nonempty(field_name, value)
    if not is_absolute_iri(text):
        raise ValueError(f"{field_name} must be an absolute IRI")
    return text


def _https_url(field_name: str, value: object, *, reject_query: bool = False) -> str:
    text = _nonempty(field_name, value)
    if not is_https_url(text, allow_query=not reject_query):
        raise ValueError(f"{field_name} must be an absolute HTTPS URL")
    return text


def _https_origin(field_name: str, value: object) -> str:
    text = _https_url(field_name, value, reject_query=True)
    parsed = urlsplit(text)
    if parsed.path not in {"", "/"}:
        raise ValueError(f"{field_name} must be an absolute HTTPS origin")
    return text.rstrip("/")


_VISIBLE_ASCII = re.compile(r"[\x21-\x7e]+")


def _mount_path(value: object) -> str:
    text = _nonempty("dsp_mount", value)
    if (
        not text.isascii()
        or _VISIBLE_ASCII.fullmatch(text) is None
        or not text.startswith("/")
        or text == "/"
        or text.endswith("/")
        or "//" in text
        or "?" in text
        or "#" in text
        or "%" in text
        or any(part in {"", ".", ".."} for part in text[1:].split("/"))
    ):
        raise ValueError("dsp_mount must be a canonical root-relative mount path")
    return text


def _publication_url(value: object) -> str:
    text = _nonempty("access_url", value)
    if text.startswith("/"):
        hexdigits = frozenset("0123456789abcdefABCDEF")
        parsed = urlsplit(text)
        if (
            parsed.scheme
            or parsed.netloc
            or parsed.fragment
            or text.startswith("//")
            or not all(
                text[index] != "%"
                or index + 2 < len(text)
                and text[index + 1] in hexdigits
                and text[index + 2] in hexdigits
                for index in range(len(text))
            )
        ):
            raise ValueError("access_url must be root-relative or an absolute HTTPS URL")
        return text
    return _https_url("access_url", text)


@dataclass(frozen=True, init=False)
class DspDatasetPublication:
    """Attach the one DSP-specific offer identifier to a neutral dataset.

    The dataset owns its distribution metadata.  The minimal DSP profile
    accepts exactly one downloadable distribution and infers its CSV or JSON
    format/media-type IRIs only when either is absent.  Other representations
    must provide both IRIs in the neutral distribution.  No file is opened,
    measured, or hashed by this envelope.

    :param dataset: Neutral dataset with exactly one distribution.
    :param offer_id: Absolute offer IRI; defaults to ``<dataset id>#offer``.
    :param access_service_id: Absolute IRI of the DSP access service through
        which alone the distribution is obtained, or ``None`` for a directly
        downloadable distribution. With the provider's own
        :attr:`DspProviderConfig.service_id` the dataset is protected: its
        distribution has no download URL, and its ``access_url`` is the URL at
        which the provider's own data plane (see
        :func:`~httk.serve.dsp.data_plane.create_data_plane_app`) serves it to
        a started transfer's credential. Any other value names a published
        catalogue service, a DSP connector elsewhere that holds the dataset
        (see :class:`~httk.serve.dsp.catalogue.MinimalDspCataloguePolicy`).
    :param license: Absolute IRI of the distribution's licence, published as
        ``dct:license``, or ``None`` to state none.
    """

    __httk_storage__: ClassVar[StorageInfo] = StorageInfo(
        storage_name="serve_dsp_publication",
        identity_name="serve_dsp_publication",
    )

    dataset: DatasetRecord
    offer_id: str | None = None
    # Deliberately part of content identity (not IdentitySkip/IdentitySkipWhenNone): a protected and
    # a plain publication of one dataset are different content, and skipping it would merge them.
    # Stores saved before this field existed must therefore be rebuilt, not upgraded.
    access_service_id: str | None = None
    # Content identity for the same reason: stores saved before this field existed must be rebuilt.
    license: str | None = None

    def __init__(
        self,
        dataset: Dataset | DatasetRecord,
        offer_id: str | None = None,
        access_service_id: str | None = None,
        license: str | None = None,
    ) -> None:
        object.__setattr__(self, "dataset", DatasetRecord.from_obj(dataset))
        object.__setattr__(self, "offer_id", offer_id)
        object.__setattr__(self, "access_service_id", access_service_id)
        object.__setattr__(self, "license", license)
        self.__post_init__()

    def __post_init__(self) -> None:
        object.__setattr__(self, "dataset", DatasetRecord.from_obj(self.dataset))
        if len(self.dataset.distributions) != 1:
            raise ValueError("DSP minimal publications must contain exactly one dataset distribution")
        distribution = self.dataset.distributions[0]
        if distribution.access_url is None:
            raise ValueError("DSP minimal dataset distributions require an access_url")
        _publication_url(distribution.access_url)
        suffix = urlsplit(distribution.access_url).path.lower()
        inferred = (
            (EU_FILE_TYPE_CSV, IANA_MEDIA_TYPE_CSV)
            if suffix.endswith(".csv")
            else (EU_FILE_TYPE_JSON, IANA_MEDIA_TYPE_JSON)
            if suffix.endswith(".json")
            else None
        )
        if inferred is None and (distribution.format_iri is None or distribution.media_type_iri is None):
            raise ValueError("non-CSV/JSON distributions require explicit format_iri and media_type_iri")
        object.__setattr__(
            self,
            "offer_id",
            _absolute_iri("offer_id", self.offer_id or f"{self.dataset.id}#offer"),
        )
        if self.access_service_id is not None:
            _absolute_iri("access_service_id", self.access_service_id)
        if self.license is not None:
            _absolute_iri("license", self.license)

    @property
    def distribution(self) -> DatasetDistribution:
        """Return the sole neutral distribution accepted by this profile."""

        return self.dataset.distributions[0]

    @property
    def distribution_id(self) -> str:
        """Return the declared distribution IRI or the profile default."""

        return self.distribution.id or f"{self.dataset.id}#distribution"

    @property
    def file_format(self) -> str:
        """Return the explicit or CSV/JSON-inferred EU file-type IRI."""

        if self.distribution.format_iri is not None:
            return self.distribution.format_iri
        return EU_FILE_TYPE_CSV if urlsplit(self.access_url).path.lower().endswith(".csv") else EU_FILE_TYPE_JSON

    @property
    def media_type(self) -> str:
        """Return the explicit or CSV/JSON-inferred IANA media-type IRI."""

        if self.distribution.media_type_iri is not None:
            return self.distribution.media_type_iri
        return IANA_MEDIA_TYPE_CSV if urlsplit(self.access_url).path.lower().endswith(".csv") else IANA_MEDIA_TYPE_JSON

    @property
    def access_url(self) -> str:
        """Return the sole distribution's validated HTTPS access URL."""

        assert self.distribution.access_url is not None
        return self.distribution.access_url

    @property
    def byte_size(self) -> int | None:
        """Return publisher-supplied size metadata from the distribution."""

        return self.distribution.byte_size

    @property
    def sha256(self) -> str | None:
        """Return publisher-supplied checksum metadata from the distribution."""

        return self.distribution.sha256

    @classmethod
    def from_obj(cls, obj: Self | Mapping[str, Any]) -> Self:
        if isinstance(obj, cls):
            return obj
        if not isinstance(obj, Mapping):
            raise TypeError(f"expected {cls.__name__} or a mapping")
        if any(not isinstance(name, str) for name in obj):
            raise ValueError("publication mapping keys must be strings")
        names = {field.name for field in fields(cls)}
        required = {
            field.name for field in fields(cls) if field.default is MISSING and field.default_factory is MISSING
        }
        missing = required.difference(obj)
        unknown = set(obj).difference(names)
        if missing or unknown:
            details = []
            if missing:
                details.append(f"missing fields: {', '.join(sorted(missing))}")
            if unknown:
                details.append(f"unknown fields: {', '.join(sorted(unknown))}")
            raise ValueError("; ".join(details))
        return cls(**{name: obj[name] for name in names if name in obj})


@dataclass(frozen=True, init=False)
class DspPublicationRecord:
    """Store exactly one dataset publication or catalogue service envelope."""

    __httk_storage__: ClassVar[StorageInfo] = StorageInfo(
        storage_name="serve_dsp_publication_envelope",
        identity_name="serve_dsp_publication_envelope",
    )

    dataset: DspDatasetPublication | None = None
    service: ServiceRecord | None = None

    def __init__(
        self,
        dataset: DspDatasetPublication | None = None,
        service: Service | ServiceRecord | None = None,
    ) -> None:
        object.__setattr__(self, "dataset", dataset)
        object.__setattr__(self, "service", service)
        self.__post_init__()

    def __post_init__(self) -> None:
        if (self.dataset is None) == (self.service is None):
            raise ValueError("DspPublicationRecord must contain exactly one of dataset or service")
        if self.dataset is not None:
            object.__setattr__(self, "dataset", DspDatasetPublication.from_obj(self.dataset))
        if self.service is not None:
            object.__setattr__(self, "service", ServiceRecord.from_obj(self.service))

    @classmethod
    def from_obj(cls, obj: Self | Mapping[str, Any]) -> Self:
        if isinstance(obj, cls):
            return obj
        if not isinstance(obj, Mapping):
            raise TypeError(f"expected {cls.__name__} or a mapping")
        if any(not isinstance(name, str) for name in obj):
            raise ValueError("publication envelope mapping keys must be strings")
        names = {field.name for field in fields(cls)}
        unknown = set(obj).difference(names)
        if unknown:
            raise ValueError(f"unknown fields: {', '.join(sorted(unknown))}")
        return cls(**{name: obj[name] for name in names if name in obj})


class DspPublicationEntry:
    """Non-OPTIMADE logical family for durable DSP publication records."""

    type = "dsp-publications"
    definition_id = None

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        raise TypeError("DspPublicationEntry is a logical entry family; store DspPublicationRecord directly")


@dataclass(frozen=True, slots=True)
class DspProviderConfig:
    """Configure global DSP minimal service and catalogue metadata.

    :param page_size: Most datasets on one catalogue response page, or
        ``None`` to answer every catalogue request with one complete page.
    """

    public_base_url: str
    service_id: str
    service_title: str
    participant_id: str
    catalog_id: str
    catalog_title: str
    catalog_description: str
    dsp_mount: str = "/dsp"
    dcat_ap_content_negotiation: bool = False
    dsp_profile: str = DSP_MINIMAL_PROFILE
    dcat_ap_profile: str = DCAT_AP_MINIMAL_PROFILE
    dcat_ap_content_negotiation_profile: str = DCAT_AP_MINIMAL_CONTENT_NEGOTIATION
    page_size: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "public_base_url", _https_origin("public_base_url", self.public_base_url))
        object.__setattr__(self, "dsp_mount", _mount_path(self.dsp_mount))
        for name in ("service_id", "participant_id", "catalog_id"):
            object.__setattr__(self, name, _absolute_iri(name, getattr(self, name)))
        for name in ("service_title", "catalog_title", "catalog_description"):
            object.__setattr__(self, name, _nonempty(name, getattr(self, name)))
        for name in ("dsp_profile", "dcat_ap_profile", "dcat_ap_content_negotiation_profile"):
            object.__setattr__(self, name, _absolute_iri(name, getattr(self, name)))
        if not isinstance(self.dcat_ap_content_negotiation, bool):
            raise TypeError("dcat_ap_content_negotiation must be a bool")
        if self.page_size is not None:
            if type(self.page_size) is not int:
                raise TypeError("page_size must be an int or None")
            if self.page_size < 1:
                raise ValueError("page_size must be at least 1")

    @property
    def connector_root_url(self) -> str:
        """Return the externally visible DSP connector root."""
        return f"{self.public_base_url}{self.dsp_mount}"

    @property
    def service_endpoint_url(self) -> str:
        """Return the externally visible versioned DSP endpoint."""
        return f"{self.connector_root_url}/{DSP_VERSION}"

    def resolve_access_url(self, access_url: str) -> str:
        """Resolve one validated publication URL against the public origin."""
        value = _publication_url(access_url)
        return f"{self.public_base_url}{value}" if value.startswith("/") else value


__all__ = [
    "DCAT_AP_3_0_1_PROFILE",
    "DCAT_AP_MINIMAL_CONTENT_NEGOTIATION",
    "DCAT_AP_MINIMAL_PROFILE",
    "DSP_2025_1_SPECIFICATION",
    "DSP_2025_1_SPECIFICATIONS",
    "DSP_CONTEXT",
    "DSP_MINIMAL_PROFILE",
    "DSP_VERSION",
    "EU_FILE_TYPE_CSV",
    "EU_FILE_TYPE_JSON",
    "HTTP_ENDPOINT_TYPE",
    "IANA_MEDIA_TYPE_CSV",
    "IANA_MEDIA_TYPE_JSON",
    "SPDX_SHA256",
    "DspDatasetPublication",
    "DspProviderConfig",
    "DspPublicationEntry",
    "DspPublicationRecord",
]
