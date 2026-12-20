"""Protected datasets: no download URL, per-transfer bearer credentials and the provider's own data plane."""

import asyncio
import hashlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pytest
from httk.core import Dataset, DatasetDistribution, Service
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from test_dsp_config import config
from test_dsp_sessions import CALLBACK, KEY, ONE, Harness, _bearer, _message, _wire

from httk.serve import ASGIAppMount, compose_asgi_apps
from httk.serve.dsp import (
    DATA_PLANE_REALM,
    DCAT_AP_3_0_1_PROFILE,
    DCAT_AP_MINIMAL_PROFILE,
    DSP_CONTEXT,
    DistributionProfile,
    DspDatasetPublication,
    DspProtocolError,
    DspProvider,
    DspPublicationRecord,
    JsonValue,
    SingleProcessMemoryStateHandler,
    create_data_plane_app,
    create_dsp_app,
)
from httk.serve.dsp.validation import dsp_contract
from httk.serve.http import AnonymousSessions, create_anonymous_session_app

BASE = "https://provider.example"
SERVICE = config().service_id
PARQUET = "http://publications.europa.eu/resource/authority/file-type/PARQUET"
PARQUET_MEDIA = "https://www.iana.org/assignments/media-types/application/vnd.apache.parquet"
CSV = "http://publications.europa.eu/resource/authority/file-type/CSV"
CSV_MEDIA = "https://www.iana.org/assignments/media-types/text/csv"
DATA_PATH = "/data/secret.parquet"
CHALLENGE = f'Bearer realm="{DATA_PLANE_REALM}"'
DENIED = (
    401,
    f'{CHALLENGE}, error="invalid_token", error_description="the data credential does not grant this resource"',
)
CONTENT = b"PAR1 protected bytes PAR1"


def protected(
    name: str = "secret",
    *,
    format_iri: str = PARQUET,
    media_type_iri: str = PARQUET_MEDIA,
    access_service_id: str | None = SERVICE,
) -> DspDatasetPublication:
    """A dataset served only through this provider's own data plane, unless ``access_service_id`` says otherwise."""
    return DspDatasetPublication(
        Dataset(
            id=f"{BASE}/datasets/{name}",
            title=f"Dataset {name}",
            description=f"Dataset {name} description",
            publisher_id="https://provider.example/participants/provider",
            publisher_name="Provider",
            distributions=(
                DatasetDistribution(
                    id=f"{BASE}/distributions/{name}",
                    access_url=f"/data/{name}.parquet",
                    format_iri=format_iri,
                    media_type_iri=media_type_iri,
                ),
            ),
        ),
        offer_id=f"{BASE}/offers/{name}",
        access_service_id=access_service_id,
    )


SECRET = protected()
OTHER = protected("other")
TABLE = DspDatasetPublication(
    Dataset(
        id=f"{BASE}/datasets/table",
        title="Dataset table",
        description="A protected text table",
        publisher_id="https://provider.example/participants/provider",
        publisher_name="Provider",
        distributions=(DatasetDistribution(id=f"{BASE}/distributions/table", access_url="/data/table.csv"),),
    ),
    offer_id=f"{BASE}/offers/table",
    access_service_id=SERVICE,
)


def offer(publication: DspDatasetPublication) -> dict[str, JsonValue]:
    assert publication.offer_id is not None
    return {
        "@id": publication.offer_id,
        "@type": "Offer",
        "target": publication.dataset.id,
        "permission": [{"action": "use"}],
    }


@dataclass
class DataHarness(Harness):
    """The session harness with protected datasets, the data plane at ``/data`` and holdable start callbacks."""

    directory: Path = Path()
    gate: asyncio.Event | None = None
    """While set to an unset event, callbacks of the ``held`` types wait for it before answering."""
    held: tuple[str, ...] = ("TransferStartMessage",)
    refuse_repeated_starts: bool = False
    """Answer ``400`` to a start of a transfer that is already ``STARTED``, as a strict consumer would."""

    def __post_init__(self) -> None:
        async def sender(url: str, message: dict[str, JsonValue]) -> int:
            self.callbacks.append((url, message))
            if self.gate is not None and message["@type"] in self.held:
                await self.gate.wait()
            if (
                self.refuse_repeated_starts
                and message["@type"] == "TransferStartMessage"
                and self.provider._state._core._transfers[str(message["providerPid"])].state == "STARTED"
            ):
                return 400
            return 503 if self.fail_callbacks else 204

        (self.directory / "secret.parquet").write_bytes(CONTENT)
        (self.directory / "other.parquet").write_bytes(b"other")
        (self.directory / "table.csv").write_bytes(b"a,b\n1,2\n")
        self.sessions = AnonymousSessions(key=KEY, clock=lambda: self.now)
        self.provider = DspProvider(
            config(dsp_mount="/dsp"),
            publications=tuple(DspPublicationRecord(dataset=item) for item in (ONE, SECRET, OTHER, TABLE)),
            authenticator=self.sessions,
            state=SingleProcessMemoryStateHandler(),
            callback_sender=sender,
            utc_clock=lambda: self.now,
        )
        self.files = {
            "/secret.parquet": (SECRET.dataset.id, self.directory / "secret.parquet"),
            "/other.parquet": (OTHER.dataset.id, self.directory / "other.parquet"),
            "/table.csv": (TABLE.dataset.id, self.directory / "table.csv"),
        }
        self.dsp_app = create_dsp_app(self.provider, endpoints={"session": create_anonymous_session_app(self.sessions)})
        self.app = compose_asgi_apps(
            [
                ASGIAppMount("/data", create_data_plane_app(self.provider, self.files)),
                ASGIAppMount("/dsp", self.dsp_app),
            ]
        )
        self.client = TestClient(self.app, base_url=BASE, follow_redirects=False)

    def __exit__(self, *exc_info: object) -> None:
        if self.gate is not None and self.client.portal is not None:
            self.client.portal.call(self.gate.set)  # a failed test never leaves a held start hanging
        super().__exit__(*exc_info)

    def secret_transfer(
        self, token: str, consumer_pid: str = "p1", *, automatic: bool = True, dataset: DspDatasetPublication = SECRET
    ) -> str:
        """Negotiate a protected dataset and request its transfer; return the transfer process identifier."""
        pid = self.negotiate(token, f"n-{consumer_pid}", offer=offer(dataset))
        agreement = self.callbacks[-1][1]["agreement"]
        assert isinstance(agreement, dict)
        verified = self.client.post(
            f"/dsp/2025-1/negotiations/{pid}/agreement/verification",
            json=_message("ContractAgreementVerificationMessage", providerPid=pid, consumerPid=f"n-{consumer_pid}"),
            headers=_bearer(token),
        )
        assert verified.status_code == 200, verified.text
        self.drain()
        response = self.request_transfer(
            token, str(agreement["@id"]), consumer_pid, automatic=automatic, format_iri=dataset.file_format
        )
        assert response.status_code == 201, response.text
        return response.json()["providerPid"]

    def request_transfer(
        self, token: str, agreement: str, consumer_pid: str, *, automatic: bool = True, format_iri: str = PARQUET
    ):
        self.provider.automatic_progression = automatic
        response = self.client.post(
            "/dsp/2025-1/transfers/request",
            json=_message(
                "TransferRequestMessage",
                consumerPid=consumer_pid,
                callbackAddress=CALLBACK,
                agreementId=agreement,
                format=format_iri,
            ),
            headers=_bearer(token),
        )
        self.drain()
        return response

    def agreement_of(self, consumer_pid: str) -> str:
        transfer = self.record_for(consumer_pid)
        return transfer.agreement_id

    def record(self, transfer: str):
        return self.client.portal.call(self.provider._state.transfer, transfer)  # type: ignore[union-attr]

    def record_for(self, consumer_pid: str):
        records = self.provider._state._core._transfers.values()
        return next(item for item in records if item.consumer_pid == consumer_pid)

    def credential(self, consumer_pid: str = "p1") -> str:
        """Return the credential of the latest start message sent for ``consumer_pid``."""
        start = [
            message
            for _url, message in self.callbacks
            if message["@type"] == "TransferStartMessage" and message["consumerPid"] == consumer_pid
        ][-1]
        address = start["dataAddress"]
        assert isinstance(address, dict)
        properties = address["endpointProperties"]
        assert isinstance(properties, list)
        values = {item["name"]: item["value"] for item in properties if isinstance(item, dict)}
        assert values["authType"] == "bearer"
        return str(values["authorization"])

    def pull(self, credential: str | None, path: str = DATA_PATH, method: str = "GET"):
        headers = {} if credential is None else {"Authorization": f"Bearer {credential}"}
        return self.client.request(method, path, headers=headers)

    def granted(self, credential: str, path: str = DATA_PATH) -> bool:
        response = self.pull(credential, path)
        if response.status_code == 200:
            return True
        assert (response.status_code, response.headers.get("www-authenticate")) == DENIED, response.text
        return False

    def wait_for_start(self, count: int = 1) -> None:
        deadline = time.monotonic() + 10
        while sum(message["@type"] == "TransferStartMessage" for _url, message in self.callbacks) < count:
            assert time.monotonic() < deadline
            time.sleep(0.01)


@pytest.fixture
def harness(tmp_path: Path):
    with DataHarness(directory=tmp_path) as value:
        yield value


def _consumer_message(harness: DataHarness, token: str, transfer: str, path_part: str, type_name: str) -> None:
    members: dict[str, JsonValue] = {"providerPid": transfer, "consumerPid": "p1"}
    if type_name in ("TransferSuspensionMessage", "TransferTerminationMessage"):
        members |= {"code": "c", "reason": ["r"]}
    response = harness.client.post(
        f"/dsp/2025-1/transfers/{transfer}/{path_part}", json=_message(type_name, **members), headers=_bearer(token)
    )
    assert response.status_code == 200, response.text


# Catalogue.


def _catalogue_distributions(provider: DspProvider) -> dict[str, dict[str, JsonValue]]:
    document = provider.dsp_catalogue({"@context": [DSP_CONTEXT], "@type": "CatalogRequestMessage"})
    datasets = document["dataset"]
    assert isinstance(datasets, list)
    result: dict[str, dict[str, JsonValue]] = {}
    for dataset in datasets:
        assert isinstance(dataset, dict)
        distributions = dataset["distribution"]
        assert isinstance(distributions, list) and isinstance(distributions[0], dict)
        result[str(dataset["@id"])] = distributions[0]
    return result


def test_protected_distributions_have_no_download_url_and_are_served_by_the_own_service(harness: DataHarness) -> None:
    distributions = _catalogue_distributions(harness.provider)
    secret = distributions[SECRET.dataset.id]
    assert "dcat:downloadURL" not in secret
    assert secret["dcat:accessURL"] == {"@id": f"{BASE}{DATA_PATH}"}
    assert secret["dcat:mediaType"] == {"@id": PARQUET_MEDIA, "@type": "dct:MediaType"}
    assert distributions[ONE.dataset.id]["dcat:downloadURL"] == {"@id": ONE.access_url}
    service = secret["accessService"]
    assert isinstance(service, dict)
    assert service["@id"] == SERVICE
    assert service["dcat:servesDataset"] == [{"@id": item.dataset.id} for item in (ONE, SECRET, OTHER, TABLE)]
    dataset = harness.provider.dsp_dataset(SECRET.dataset.id)
    dsp_contract().validate("https://w3id.org/dspace/2025/1/catalog/dataset-schema.json", dataset)
    dsp_contract().validate(
        "https://schemas.httk.org/dsp/2025-1/dcat-ap-catalogue.json", harness.provider.dcat_catalogue()
    )


def test_companion_services_serve_only_downloadable_datasets_unless_listed() -> None:
    default = Service(
        "https://provider.example/services/dcat-ap",
        "DCAT-AP catalogue",
        "https://provider.example/dcat-ap/",
        (DCAT_AP_MINIMAL_PROFILE, DCAT_AP_3_0_1_PROFILE),
    )
    listed = Service(
        "https://provider.example/services/listed",
        "Listed",
        "https://provider.example/listed/",
        (DCAT_AP_MINIMAL_PROFILE,),
        serves_dataset_ids=(ONE.dataset.id, SECRET.dataset.id),
    )
    provider = DspProvider(
        config(),
        publications=(
            DspPublicationRecord(dataset=ONE),
            DspPublicationRecord(dataset=SECRET),
            DspPublicationRecord(service=default),
            DspPublicationRecord(service=listed),
        ),
        authenticator=AnonymousSessions(key=KEY),
        state=SingleProcessMemoryStateHandler(),
    )
    services = {item.id: item.serves_dataset_ids for item in provider.profile.dcat_data_services}
    assert services == {default.id: (ONE.dataset.id,), listed.id: (ONE.dataset.id, SECRET.dataset.id)}


def test_only_a_provider_with_an_authenticator_publishes_protected_datasets(tmp_path: Path) -> None:
    catalogue_only = DspProvider(
        config(), publications=(DspPublicationRecord(dataset=ONE), DspPublicationRecord(dataset=SECRET))
    )
    with pytest.raises(ValueError, match="protected datasets require a provider with an authenticator"):
        _ = catalogue_only.profile
    with pytest.raises(ValueError, match="authenticator"):
        create_data_plane_app(catalogue_only, {"/secret.parquet": (SECRET.dataset.id, tmp_path / "x")})


@pytest.mark.parametrize(
    ("publication", "message"),
    [
        (
            protected(access_service_id="https://partner.example/services/dsp"),
            "must name a published catalogue service",
        ),
        (protected(media_type_iri="https://example.org/media/parquet"), "IANA media-type IRI"),
        (protected(media_type_iri="https://www.iana.org/assignments/media-types/application"), "IANA media-type IRI"),
    ],
)
def test_unsupported_protected_publications_fail_at_snapshot(publication: DspDatasetPublication, message: str) -> None:
    provider = DspProvider(
        config(),
        publications=(DspPublicationRecord(dataset=ONE), DspPublicationRecord(dataset=publication)),
        authenticator=AnonymousSessions(key=KEY),
        state=SingleProcessMemoryStateHandler(),
    )
    with pytest.raises(ValueError, match=message):
        _ = provider.profile


def test_access_service_id_must_be_an_absolute_iri() -> None:
    with pytest.raises(ValueError, match="access_service_id"):
        protected(access_service_id="services/dsp")
    mapping = {"dataset": SECRET.dataset, "offer_id": SECRET.offer_id, "access_service_id": SERVICE}
    assert DspDatasetPublication.from_obj(mapping) == SECRET


def test_data_plane_arguments_are_validated(harness: DataHarness, tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="DspProvider"):
        create_data_plane_app(object(), {})  # type: ignore[arg-type]
    for files in ({"/x": ("id", "x")}, {"/x": ("id",)}, {1: ("id", tmp_path)}, [("/x", ("id", tmp_path))]):
        with pytest.raises(TypeError, match="pairs"):
            create_data_plane_app(harness.provider, files)  # type: ignore[arg-type]
    for path in ("x", "/"):
        with pytest.raises(ValueError, match="absolute file paths"):
            create_data_plane_app(harness.provider, {path: ("id", tmp_path)})


# Credentials and authorization.


def test_a_protected_transfer_starts_with_a_bearer_credential_of_which_only_the_digest_is_kept(
    harness: DataHarness,
) -> None:
    token = harness.token()
    transfer = harness.secret_transfer(token)
    start = harness.callbacks[-1][1]
    dsp_contract().validate("https://w3id.org/dspace/2025/1/transfer/transfer-start-message-schema.json", start)
    credential = harness.credential()
    assert start["dataAddress"] == {
        "@type": "DataAddress",
        "endpointType": "https://w3id.org/idsa/v4.1/HTTP",
        "endpoint": f"{BASE}{DATA_PATH}",
        "endpointProperties": [
            {"@type": "EndpointProperty", "name": "authorization", "value": credential},
            {"@type": "EndpointProperty", "name": "authType", "value": "bearer"},
        ],
    }
    assert len(credential) >= 43
    record = harness.record(transfer)
    assert record.data_credential_sha256 == hashlib.sha256(credential.encode()).hexdigest()
    assert credential not in repr(record)
    assert credential not in repr(harness.provider._state._core.__dict__)
    state = harness.client.get(f"/dsp/2025-1/transfers/{transfer}", headers=_bearer(token))
    assert state.status_code == 200 and credential not in state.text
    # A data credential is not a session token, nor a session token a data credential.
    assert harness.client.get(f"/dsp/2025-1/transfers/{transfer}", headers=_bearer(credential)).status_code == 401
    assert not harness.granted(token)
    # A downloadable dataset's start carries no credential.
    plain = harness.client.portal.call(harness.provider.authorize_data_access, credential, ONE.dataset.id)  # type: ignore[union-attr]
    assert plain is None


def test_the_data_plane_serves_the_file_with_the_distributions_media_type(harness: DataHarness) -> None:
    token = harness.token()
    harness.secret_transfer(token)
    credential = harness.credential()
    pulled = harness.pull(credential)
    assert pulled.status_code == 200, pulled.text
    assert pulled.content == CONTENT
    assert pulled.headers["content-type"] == "application/vnd.apache.parquet"
    assert pulled.headers["cache-control"] == "no-store"
    head = harness.pull(credential, method="HEAD")
    assert head.status_code == 200 and head.content == b""
    assert head.headers["content-length"] == str(len(CONTENT))
    assert head.headers["content-type"] == pulled.headers["content-type"]
    assert head.headers["cache-control"] == "no-store"


def _republish_secret(harness: DataHarness, replacement: DspDatasetPublication | None) -> None:
    harness.republish(ONE, *(() if replacement is None else (replacement,)), OTHER)


_CHANGES: dict[str, Callable[[DataHarness, str, str], None]] = {
    "suspended": lambda h, token, transfer: _consumer_message(
        h, token, transfer, "suspension", "TransferSuspensionMessage"
    ),
    "completed": lambda h, token, transfer: _consumer_message(
        h, token, transfer, "completion", "TransferCompletionMessage"
    ),
    "terminated": lambda h, token, transfer: _consumer_message(
        h, token, transfer, "termination", "TransferTerminationMessage"
    ),
    "provider-suspended": lambda h, _token, transfer: h.call(lambda: h.provider.suspend_transfer(transfer)),
    "provider-terminated": lambda h, _token, transfer: h.call(lambda: h.provider.terminate_transfer(transfer)),
    "withdrawn": lambda h, _token, _transfer: _republish_secret(h, None),
    "format": lambda h, _token, _transfer: _republish_secret(h, protected(format_iri=CSV, media_type_iri=CSV_MEDIA)),
    "downloadable": lambda h, _token, _transfer: _republish_secret(h, protected(access_service_id=None)),
}


@pytest.mark.parametrize("change", sorted(_CHANGES))
def test_the_credential_ends_with_the_transfer_state_or_the_publication(harness: DataHarness, change: str) -> None:
    token = harness.token()
    transfer = harness.secret_transfer(token)
    credential = harness.credential()
    assert harness.granted(credential)
    _CHANGES[change](harness, token, transfer)
    assert not harness.granted(credential)
    if change == "withdrawn":
        _republish_secret(harness, SECRET)
        assert harness.granted(credential)


def test_an_out_of_sync_transfer_grants_nothing_while_still_started(harness: DataHarness) -> None:
    token = harness.token()
    transfer = harness.secret_transfer(token)
    credential = harness.credential()
    harness.fail_callbacks = True
    with pytest.raises(DspProtocolError):
        harness.call(lambda: harness.provider.suspend_transfer(transfer))
    harness.drain()
    record = harness.record(transfer)
    assert record.state == "STARTED" and record.delivery.out_of_sync
    assert not harness.granted(credential)


def test_the_credential_ends_when_the_session_expires(harness: DataHarness) -> None:
    token = harness.token()
    transfer = harness.secret_transfer(token)
    credential = harness.credential()
    expires = harness.record(transfer).consumer_expires_at
    assert expires is not None
    harness.now = expires - timedelta(microseconds=1)
    assert harness.granted(credential)
    harness.now = expires  # before any sweep has run
    assert not harness.granted(credential)


def test_a_credential_grants_only_its_own_agreements_dataset(harness: DataHarness) -> None:
    token = harness.token()
    harness.secret_transfer(token)
    secret = harness.credential()
    harness.secret_transfer(token, "p2", dataset=OTHER)
    other = harness.credential("p2")
    assert harness.granted(secret) and harness.granted(other, "/data/other.parquet")
    assert not harness.granted(secret, "/data/other.parquet")
    assert not harness.granted(other)


def test_a_consumer_resume_restores_and_a_provider_resume_replaces_the_credential(harness: DataHarness) -> None:
    token = harness.token()
    transfer = harness.secret_transfer(token)
    credential = harness.credential()
    _consumer_message(harness, token, transfer, "suspension", "TransferSuspensionMessage")
    _consumer_message(harness, token, transfer, "start", "TransferStartMessage")
    assert harness.granted(credential)
    harness.call(lambda: harness.provider.suspend_transfer(transfer))
    harness.call(lambda: harness.provider.start_transfer(transfer))
    renewed = harness.credential()
    assert renewed != credential
    assert not harness.granted(credential) and harness.granted(renewed)
    assert list(harness.provider._state._core._data_credentials.values()) == [transfer]


def test_a_pending_start_grants_only_its_own_credential_and_a_failed_one_grants_nothing(harness: DataHarness) -> None:
    token = harness.token()
    transfer = harness.secret_transfer(token)
    old = harness.credential()
    harness.call(lambda: harness.provider.suspend_transfer(transfer))
    harness.gate = asyncio.Event()
    portal = harness.client.portal
    assert portal is not None
    delivery = portal.start_task_soon(harness.provider.start_transfer, transfer)
    harness.wait_for_start(2)
    new = harness.credential()
    assert harness.record(transfer).state == "SUSPENDED"
    assert harness.granted(new)  # the consumer may pull before the commit
    assert not harness.granted(old)
    harness.fail_callbacks = True
    portal.call(harness.gate.set)
    with pytest.raises(DspProtocolError):
        delivery.result(timeout=10)
    harness.drain()
    assert not harness.granted(old) and not harness.granted(new)


def test_a_cancelled_start_grants_nothing(harness: DataHarness) -> None:
    token = harness.token()
    transfer = harness.secret_transfer(token, automatic=False)
    harness.gate = asyncio.Event()
    portal = harness.client.portal
    assert portal is not None
    delivery = portal.start_task_soon(harness.provider.start_transfer, transfer)
    harness.wait_for_start()
    credential = harness.credential()
    assert harness.record(transfer).state == "REQUESTED"
    assert harness.granted(credential)
    delivery.cancel()
    deadline = time.monotonic() + 10
    while harness.record(transfer).pending_transition is not None:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    record = harness.record(transfer)
    assert record.state == "REQUESTED" and record.delivery.out_of_sync
    assert not harness.granted(credential)


def test_credentials_never_reach_the_logs(harness: DataHarness, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        token = harness.token()
        transfer = harness.secret_transfer(token)
        credentials = [harness.credential()]
        harness.call(lambda: harness.provider.suspend_transfer(transfer))
        harness.fail_callbacks = True
        harness.call(lambda: harness.provider._run_automatic(harness.provider.start_transfer(transfer)))
        harness.drain()
        credentials.append(harness.credential())
        harness.pull(credentials[0])
    assert "automatic DSP callback failed" in caplog.text
    for credential in credentials:
        assert credential not in caplog.text


# Replayed transfer requests.


def test_a_replayed_request_for_a_started_transfer_resends_the_start_with_a_replacing_credential(
    harness: DataHarness,
) -> None:
    token = harness.token()
    transfer = harness.secret_transfer(token)
    old = harness.credential()
    agreement = harness.agreement_of("p1")
    callbacks = len(harness.callbacks)
    replay = harness.request_transfer(token, agreement, "p1")
    assert replay.status_code == 201, replay.text
    assert replay.json()["providerPid"] == transfer and replay.json()["state"] == "STARTED"
    assert len(harness.callbacks) == callbacks + 1
    new = harness.credential()
    assert new != old
    assert not harness.granted(old) and harness.granted(new)
    assert list(harness.provider._state._core._data_credentials.values()) == [transfer]
    assert harness.record(transfer).state == "STARTED"
    # Without automatic progression a replay only answers.
    assert harness.request_transfer(token, agreement, "p1", automatic=False).status_code == 201
    assert len(harness.callbacks) == callbacks + 1


@pytest.mark.parametrize("failure", ["refused", "unreachable"])
def test_an_undelivered_repeated_start_changes_nothing(
    harness: DataHarness, failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A consumer that already has the start may refuse it again; the transfer and its credential stay."""
    token = harness.token()
    transfer = harness.secret_transfer(token)
    old = harness.credential()
    harness.refuse_repeated_starts = failure == "refused"
    harness.fail_callbacks = failure == "unreachable"
    callbacks = len(harness.callbacks)
    with caplog.at_level(logging.DEBUG, logger="httk.serve.dsp"):
        assert harness.request_transfer(token, harness.agreement_of("p1"), "p1").status_code == 201
    provider_records = [item for item in caplog.records if item.name == "httk.serve.dsp.provider"]
    assert [(item.levelno, item.getMessage().split(":")[0]) for item in provider_records] == [
        (logging.INFO, "repeated DSP transfer start was not sent or not acknowledged")
    ]
    starts = [message for _url, message in harness.callbacks[callbacks:]]
    assert {message["@type"] for message in starts} == {"TransferStartMessage"}  # no termination follows
    new = harness.credential()
    assert new != old
    record = harness.record(transfer)
    assert record.state == "STARTED" and not record.delivery.out_of_sync and record.pending_transition is None
    assert harness.granted(old) and not harness.granted(new)
    assert list(harness.provider._state._core._data_credentials.values()) == [transfer]
    assert old not in caplog.text and new not in caplog.text


def _replay_held(harness: DataHarness, token: str) -> None:
    """Replay the ``p1`` transfer request with automatic progression, without draining its callbacks."""
    harness.provider.automatic_progression = True
    request = _message(
        "TransferRequestMessage",
        consumerPid="p1",
        callbackAddress=CALLBACK,
        agreementId=harness.agreement_of("p1"),
        format=PARQUET,
    )
    assert harness.client.post("/dsp/2025-1/transfers/request", json=request, headers=_bearer(token)).status_code == 201


def test_a_cancelled_repeated_start_changes_nothing(harness: DataHarness) -> None:
    token = harness.token()
    transfer = harness.secret_transfer(token)
    old = harness.credential()
    harness.gate = asyncio.Event()
    _replay_held(harness, token)
    harness.wait_for_start(2)
    new = harness.credential()
    harness.client.portal.call(harness.provider.cancel_automatic)  # type: ignore[union-attr]
    record = harness.record(transfer)
    assert record.state == "STARTED" and not record.delivery.out_of_sync and record.pending_transition is None
    assert harness.granted(old) and not harness.granted(new)
    assert list(harness.provider._state._core._data_credentials.values()) == [transfer]


def test_a_repeated_start_racing_a_provider_suspension_is_not_sent(harness: DataHarness) -> None:
    token = harness.token()
    transfer = harness.secret_transfer(token)
    old = harness.credential()
    harness.held = ("TransferSuspensionMessage",)
    harness.gate = asyncio.Event()
    portal = harness.client.portal
    assert portal is not None
    callbacks = len(harness.callbacks)
    suspension = portal.start_task_soon(harness.provider.suspend_transfer, transfer)
    deadline = time.monotonic() + 10
    while len(harness.callbacks) == callbacks:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert not harness.granted(old)
    _replay_held(harness, token)
    harness.drain()
    assert [message["@type"] for _url, message in harness.callbacks[callbacks:]] == ["TransferSuspensionMessage"]
    assert not harness.granted(old)
    portal.call(harness.gate.set)
    suspension.result(timeout=10)
    assert harness.record(transfer).state == "SUSPENDED"
    assert not harness.granted(old)
    assert list(harness.provider._state._core._data_credentials.values()) == [transfer]


def test_the_expiry_sweep_ends_a_protected_transfers_access(harness: DataHarness) -> None:
    token = harness.token()
    transfer = harness.secret_transfer(token)
    credential = harness.credential()
    expires = harness.record(transfer).consumer_expires_at
    assert expires is not None
    harness.now = expires
    harness.call(harness.provider.terminate_expired)
    harness.drain()
    assert harness.record(transfer).state == "TERMINATED"
    harness.now = expires - timedelta(microseconds=1)  # only the sweep's termination refuses it now
    assert not harness.granted(credential)


def test_both_credentials_grant_while_a_repeated_start_is_delivered(harness: DataHarness) -> None:
    token = harness.token()
    transfer = harness.secret_transfer(token)
    old = harness.credential()
    harness.gate = asyncio.Event()
    agreement = harness.agreement_of("p1")
    harness.provider.automatic_progression = True
    request = _message(
        "TransferRequestMessage", consumerPid="p1", callbackAddress=CALLBACK, agreementId=agreement, format=PARQUET
    )
    assert harness.client.post("/dsp/2025-1/transfers/request", json=request, headers=_bearer(token)).status_code == 201
    harness.wait_for_start(2)
    new = harness.credential()
    assert harness.granted(old) and harness.granted(new)
    harness.client.portal.call(harness.gate.set)  # type: ignore[union-attr]
    harness.drain()
    assert not harness.granted(old) and harness.granted(new)
    assert harness.record(transfer).data_credential_sha256 == hashlib.sha256(new.encode()).hexdigest()


@pytest.mark.parametrize("action", ["suspend", "terminate", "complete"])
def test_a_pending_provider_transition_ends_the_access_at_once(harness: DataHarness, action: str) -> None:
    token = harness.token()
    transfer = harness.secret_transfer(token)
    credential = harness.credential()
    harness.held = ("TransferSuspensionMessage", "TransferTerminationMessage", "TransferCompletionMessage")
    harness.gate = asyncio.Event()
    method = {
        "suspend": harness.provider.suspend_transfer,
        "terminate": harness.provider.terminate_transfer,
        "complete": harness.provider.complete_transfer,
    }[action]
    portal = harness.client.portal
    assert portal is not None
    callbacks = len(harness.callbacks)
    delivery = portal.start_task_soon(method, transfer)
    deadline = time.monotonic() + 10
    while len(harness.callbacks) == callbacks:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    record = harness.record(transfer)
    assert record.state == "STARTED" and record.pending_transition is not None
    assert not harness.granted(credential)
    portal.call(harness.gate.set)
    delivery.result(timeout=10)
    assert not harness.granted(credential)


def test_a_replayed_request_during_a_pending_start_mints_one_credential(harness: DataHarness) -> None:
    token = harness.token()
    _pid = harness.negotiate(token, "n1", offer=offer(SECRET))
    agreement = harness.callbacks[-1][1]["agreement"]
    assert isinstance(agreement, dict)
    verified = harness.client.post(
        f"/dsp/2025-1/negotiations/{_pid}/agreement/verification",
        json=_message("ContractAgreementVerificationMessage", providerPid=_pid, consumerPid="n1"),
        headers=_bearer(token),
    )
    assert verified.status_code == 200
    harness.drain()
    harness.gate = asyncio.Event()
    harness.provider.automatic_progression = True
    request = _message(
        "TransferRequestMessage",
        consumerPid="p1",
        callbackAddress=CALLBACK,
        agreementId=str(agreement["@id"]),
        format=PARQUET,
    )
    first = harness.client.post("/dsp/2025-1/transfers/request", json=request, headers=_bearer(token))
    assert first.status_code == 201, first.text
    harness.wait_for_start()
    replay = harness.client.post("/dsp/2025-1/transfers/request", json=request, headers=_bearer(token))
    assert replay.status_code == 201 and replay.json() == first.json()
    harness.client.portal.call(harness.gate.set)  # type: ignore[union-attr]
    harness.drain()
    assert sum(message["@type"] == "TransferStartMessage" for _url, message in harness.callbacks) == 1
    assert list(harness.provider._state._core._data_credentials.values()) == [first.json()["providerPid"]]
    assert harness.granted(harness.credential())


@pytest.mark.parametrize(
    ("path_part", "type_name", "state"),
    [
        ("completion", "TransferCompletionMessage", "COMPLETED"),
        ("termination", "TransferTerminationMessage", "TERMINATED"),
        ("suspension", "TransferSuspensionMessage", "SUSPENDED"),
    ],
)
def test_a_replayed_request_for_a_settled_transfer_answers_its_state_and_sends_nothing(
    harness: DataHarness, path_part: str, type_name: str, state: str
) -> None:
    token = harness.token()
    transfer = harness.secret_transfer(token)
    credential = harness.credential()
    _consumer_message(harness, token, transfer, path_part, type_name)
    callbacks = len(harness.callbacks)
    replay = harness.request_transfer(token, harness.agreement_of("p1"), "p1")
    assert replay.status_code == 201, replay.text
    assert replay.json()["state"] == state and replay.json()["providerPid"] == transfer
    assert len(harness.callbacks) == callbacks
    assert not harness.granted(credential)


# The data plane over HTTP.


def test_the_data_plane_answers_as_an_rfc6750_protected_resource(harness: DataHarness) -> None:
    token = harness.token()
    harness.secret_transfer(token)
    credential = harness.credential()
    required = (401, CHALLENGE)
    cases: list[tuple[str, list[tuple[str, str]], tuple[int, str]]] = [
        (DATA_PATH, [], required),
        (DATA_PATH, [("Authorization", f"Basic {credential}")], required),
        (DATA_PATH, [("Authorization", credential)], required),
        (
            DATA_PATH,
            [("Authorization", "Bearer")],
            (400, f'{CHALLENGE}, error="invalid_request", error_description="the Bearer credential holds no token"'),
        ),
        (
            DATA_PATH,
            [("Authorization", "Bearer  \t ")],
            (400, f'{CHALLENGE}, error="invalid_request", error_description="the Bearer credential holds no token"'),
        ),
        (
            DATA_PATH,
            [("Authorization", f"Bearer {credential}"), ("Authorization", f"Bearer {credential}")],
            (400, f'{CHALLENGE}, error="invalid_request", error_description="send exactly one Authorization field"'),
        ),
        (DATA_PATH, [("Authorization", f"Bearer {credential}x")], DENIED),
        ("/data/unknown.parquet", [("Authorization", f"Bearer {credential}")], DENIED),
        ("/data/", [("Authorization", f"Bearer {credential}")], DENIED),
        ("/data/unknown.parquet", [], required),
    ]
    for path, headers, (status, challenge) in cases:
        response = harness.client.request("GET", path, headers=headers)
        assert (response.status_code, response.headers.get("www-authenticate")) == (status, challenge), path
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["error"]
    # A control character never reaches the data plane: the composing parent answers its fixed 404.
    response = harness.client.get("/data/secret.parquet%0A", headers={"Authorization": f"Bearer {credential}"})
    assert (response.status_code, response.text) == (404, "Not Found")
    assert "www-authenticate" not in response.headers
    # A credential that grants nothing here looks the same on a known and an unknown path.
    wrong = "x" * 43
    assert _wire(harness.pull(wrong)) == _wire(harness.pull(wrong, "/data/unknown.parquet"))
    assert _wire(harness.pull(credential, "/data/unknown.parquet")) == _wire(harness.pull(wrong))
    for path in (DATA_PATH, "/data/unknown.parquet"):
        for method in ("POST", "PUT", "DELETE", "OPTIONS"):
            refused = harness.client.request(method, path)
            assert refused.status_code == 405 and refused.headers["allow"] == "GET, HEAD"
            assert refused.headers["cache-control"] == "no-store"
            assert "www-authenticate" not in refused.headers
    assert harness.granted(credential)


def test_an_unreadable_file_is_an_internal_error(harness: DataHarness) -> None:
    token = harness.token()
    harness.secret_transfer(token)
    (harness.directory / "secret.parquet").unlink()
    response = harness.pull(harness.credential())
    assert response.status_code == 500
    assert response.json() == {"error": "server_error", "error_description": "internal error"}
    assert response.headers["cache-control"] == "no-store"


def test_the_data_plane_runs_standalone_with_lifespan_and_closes_websockets(harness: DataHarness) -> None:
    token = harness.token()
    harness.secret_transfer(token)
    credential = harness.credential()
    with TestClient(create_data_plane_app(harness.provider, harness.files)) as client:
        assert client.get("/secret.parquet", headers=_bearer(credential)).content == CONTENT
        with pytest.raises(WebSocketDisconnect) as closed, client.websocket_connect("/secret.parquet"):
            pass
        assert closed.value.code == 1008


@pytest.mark.parametrize("range_header", ["bytes=0-3", "garbage", "bytes=999999-"])
def test_range_requests_get_the_whole_file(harness: DataHarness, range_header: str) -> None:
    token = harness.token()
    harness.secret_transfer(token)
    headers = {"Authorization": f"Bearer {harness.credential()}", "Range": range_header, "If-Range": "x"}
    for method in ("GET", "HEAD"):
        response = harness.client.request(method, DATA_PATH, headers=headers)
        assert response.status_code == 200, response.text
        assert response.content == (CONTENT if method == "GET" else b"")
        assert response.headers["content-length"] == str(len(CONTENT))
        assert response.headers["cache-control"] == "no-store"
        assert "accept-ranges" not in response.headers
        assert "content-range" not in response.headers


def test_a_text_media_type_is_sent_exactly(harness: DataHarness) -> None:
    token = harness.token()
    harness.secret_transfer(token, dataset=TABLE)
    response = harness.pull(harness.credential(), "/data/table.csv")
    assert response.status_code == 200, response.text
    assert response.headers.get_list("content-type") == ["text/csv"]
    assert response.content == b"a,b\n1,2\n"


def test_a_mapped_directory_is_a_json_internal_error(harness: DataHarness, tmp_path: Path) -> None:
    token = harness.token()
    harness.secret_transfer(token)
    directory = tmp_path / "directory"
    directory.mkdir()
    app = create_data_plane_app(harness.provider, {"/secret.parquet": (SECRET.dataset.id, directory)})
    with TestClient(app) as client:
        response = client.get("/secret.parquet", headers=_bearer(harness.credential()))
    assert response.status_code == 500
    assert response.json() == {"error": "server_error", "error_description": "internal error"}
    assert response.headers["cache-control"] == "no-store"


def test_a_failure_inside_the_file_response_is_a_json_internal_error(
    harness: DataHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = harness.token()
    harness.secret_transfer(token)

    async def broken(*_args: object) -> None:
        raise RuntimeError("broken file response")

    monkeypatch.setattr("starlette.responses.FileResponse.__call__", broken)
    app = create_data_plane_app(harness.provider, harness.files)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/secret.parquet", headers=_bearer(harness.credential()))
    assert response.status_code == 500
    assert response.json() == {"error": "server_error", "error_description": "internal error"}
    assert response.headers["cache-control"] == "no-store"


def test_content_negotiation_needs_a_catalogue_service_listing_the_protected_datasets() -> None:
    profiles = (DCAT_AP_MINIMAL_PROFILE, DCAT_AP_3_0_1_PROFILE)
    implicit = Service(
        "https://provider.example/services/dcat-ap", "DCAT-AP", "https://provider.example/dcat-ap/", profiles
    )
    explicit = Service(
        "https://provider.example/services/dcat-ap",
        "DCAT-AP",
        "https://provider.example/dcat-ap/",
        profiles,
        serves_dataset_ids=(ONE.dataset.id, SECRET.dataset.id),
    )

    def provider(service: Service) -> DspProvider:
        return DspProvider(
            config(dcat_ap_content_negotiation=True),
            publications=(
                DspPublicationRecord(dataset=ONE),
                DspPublicationRecord(dataset=SECRET),
                DspPublicationRecord(service=service),
            ),
            authenticator=AnonymousSessions(key=KEY),
            state=SingleProcessMemoryStateHandler(),
        )

    with pytest.raises(ValueError, match="protected datasets must be listed"):
        _ = provider(implicit).profile
    catalogue = provider(explicit).dcat_catalogue()
    services = catalogue["service"]
    assert isinstance(services, list) and len(services) == 2
    dsp_contract().validate("https://schemas.httk.org/dsp/2025-1/dcat-ap-catalogue.json", catalogue)


def test_distribution_download_url_is_a_required_keyword() -> None:
    profile = DspProvider(
        config(), publications=(DspPublicationRecord(dataset=ONE),), authenticator=AnonymousSessions(key=KEY)
    ).profile.datasets[0]
    distribution = profile.distribution
    values = (
        distribution.id,
        distribution.format,
        distribution.file_format,
        distribution.media_type,
        distribution.access_url,
        distribution.data_service,
    )
    with pytest.raises(TypeError):
        DistributionProfile(*values)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        DistributionProfile(*values, distribution.access_url)  # type: ignore[call-arg]
    assert DistributionProfile(*values, download_url=None).download_url is None


def test_data_plane_sets_nosniff_on_files_and_errors(tmp_path: Path) -> None:
    with DataHarness(directory=tmp_path) as harness:
        token = harness.token()
        harness.secret_transfer(token)
        credential = harness.credential()
        ok = harness.client.get(DATA_PATH, headers={"Authorization": f"Bearer {credential}"})
        unauth = harness.client.get(DATA_PATH)
        wrong_method = harness.client.post(DATA_PATH)
    assert ok.status_code == 200
    assert ok.headers["x-content-type-options"] == "nosniff"
    assert unauth.status_code == 401
    assert unauth.headers["x-content-type-options"] == "nosniff"
    assert wrong_method.status_code == 405
    assert wrong_method.headers["x-content-type-options"] == "nosniff"
