"""Catalogue pagination, distribution licences and datasets held at another DSP connector."""

from collections.abc import Iterator
from dataclasses import field, make_dataclass, replace
from pathlib import Path

import pytest
from httk.core import DatasetRecord, Service, ServiceRecord
from httk.store import Backend, SqlStore
from httk.store.storage_layout import StorageLayoutUpgradeRequiredError
from starlette.testclient import TestClient
from test_dsp_config import config, publication
from test_dsp_data_plane import SECRET, DataHarness
from test_dsp_sessions import CALLBACK, ONE, TWO, Harness, _bearer, _message, _validated_error

import httk.serve.dsp.config as dsp_config
from httk.serve import ASGIAppMount, compose_asgi_apps
from httk.serve.dsp import (
    DCAT_AP_3_0_1_PROFILE,
    DCAT_AP_MINIMAL_PROFILE,
    DSP_2025_1_SPECIFICATION,
    DSP_2025_1_SPECIFICATIONS,
    DSP_CONTEXT,
    DspDatasetPublication,
    DspProtocolError,
    DspProvider,
    DspPublicationEntry,
    DspPublicationRecord,
    JsonValue,
    catalogue_fingerprint,
    create_dsp_app,
)
from httk.serve.dsp.serializers import serialize_dsp_catalogue
from httk.serve.dsp.validation import dsp_contract
from httk.serve.http import AnonymousSessions

BASE = "https://provider.example"
ROOT = f"{BASE}/dsp"
PAGE_PATH = "/dsp/2025-1/catalog/request"
LICENSE = "https://creativecommons.org/licenses/by/4.0/"
PARTNER = "https://partner.example/services/dsp"
PARTNER_ENDPOINT = "https://partner.example/dsp/2025-1"
DCAT_ACCEPT = 'application/ld+json; profile="https://semiceu.github.io/DCAT-AP/releases/3.0.1/"'
NAMES = ("a", "b", "c", "d", "e")


def request() -> dict[str, JsonValue]:
    return {"@context": [DSP_CONTEXT], "@type": "CatalogRequestMessage"}


def link_values(response) -> list[tuple[str, str]]:
    """Return every ``(relation, target)`` of a response's ``Link`` field lines, duplicates included."""
    found: list[tuple[str, str]] = []
    for line in response.headers.get_list("link"):
        for item in line.split(", "):
            target, relation = item.split("; rel=")
            found.append((relation.strip('"'), target.strip("<>")))
    return found


def links(response) -> dict[str, str]:
    """Map each ``Link`` relation of a response to its target, asserting no relation is doubled."""
    values = link_values(response)
    found = dict(values)
    assert len(found) == len(values), values
    assert len(response.headers.get_list("vary")) <= 1
    return found


def records(
    *publications: DspDatasetPublication, services: tuple[Service, ...] = ()
) -> tuple[DspPublicationRecord, ...]:
    return (
        *(DspPublicationRecord(dataset=item) for item in publications),
        *(DspPublicationRecord(service=item) for item in services),
    )


def client(provider: DspProvider) -> TestClient:
    """Serve ``provider`` mounted at ``/dsp``, as its configuration says."""
    app = compose_asgi_apps([ASGIAppMount("/dsp", create_dsp_app(provider))])
    return TestClient(app, base_url=BASE, follow_redirects=False)


@pytest.fixture
def store() -> Iterator[SqlStore]:
    value = SqlStore(Backend.sqlite(), entry_records={DspPublicationEntry: DspPublicationRecord})
    for name in NAMES:
        value.save(DspPublicationRecord(dataset=publication(name)))
    yield value
    value.close()


# Pagination.


def test_page_size_must_be_a_positive_int_or_none() -> None:
    assert config().page_size is None
    assert config(page_size=1).page_size == 1
    for value in (0, -1):
        with pytest.raises(ValueError, match="page_size"):
            config(page_size=value)
    for value in (True, 1.5, "2"):
        with pytest.raises(TypeError, match="page_size"):
            config(page_size=value)


def test_snapshot_pinned_pages_link_absolutely_below_the_mount(store: SqlStore) -> None:
    provider = DspProvider(config(dsp_mount="/dsp", page_size=2), store=store)
    fingerprint = catalogue_fingerprint(provider.dsp_catalogue(request()))
    complete = provider.dsp_catalogue(request())
    with client(provider) as http:
        first = http.post(PAGE_PATH, json=request())
        assert first.status_code == 200
        assert first.headers["etag"] == f'W/"{fingerprint}"'
        assert links(first) == {"next": f"{ROOT}/2025-1/catalog/request?page=1&snapshot={fingerprint}"}

        pages = [first]
        while "next" in links(pages[-1]):
            response = http.post(links(pages[-1])["next"].removeprefix(BASE), json=request())
            assert response.status_code == 200, response.text
            assert response.headers["etag"] == first.headers["etag"]
            pages.append(response)
        assert [len(page.json()["dataset"]) for page in pages] == [2, 2, 1]
        assert links(pages[1]) == {
            "next": f"{ROOT}/2025-1/catalog/request?page=2&snapshot={fingerprint}",
            "previous": f"{ROOT}/2025-1/catalog/request?page=0&snapshot={fingerprint}",
        }
        assert links(pages[2]) == {"previous": f"{ROOT}/2025-1/catalog/request?page=1&snapshot={fingerprint}"}
        assert [item for page in pages for item in page.json()["dataset"]] == complete["dataset"]
        common = [{key: value for key, value in page.json().items() if key != "dataset"} for page in pages]
        assert common == [{key: value for key, value in complete.items() if key != "dataset"}] * 3

        previous = http.post(links(pages[1])["previous"].removeprefix(BASE), json=request())
        assert previous.json() == first.json()
        again = http.post(PAGE_PATH, json=request())
        assert again.headers["etag"] == first.headers["etag"]


@pytest.mark.parametrize(
    "query",
    [
        "?page=1",
        "?snapshot={fingerprint}",
        "?page=3&snapshot={fingerprint}",
        "?page=99&snapshot={fingerprint}",
        "?page=-1&snapshot={fingerprint}",
        "?page=01&snapshot={fingerprint}",
        "?page=+1&snapshot={fingerprint}",
        "?page=1.0&snapshot={fingerprint}",
        "?page=&snapshot={fingerprint}",
        "?page=%C2%B9&snapshot={fingerprint}",
        "?page=" + "9" * 5000 + "&snapshot={fingerprint}",
        "?page=1&snapshot=" + "0" * 32,
        "?page=1&snapshot={fingerprint}x",
    ],
)
def test_malformed_out_of_range_or_foreign_page_references_are_not_found(store: SqlStore, query: str) -> None:
    provider = DspProvider(config(dsp_mount="/dsp", page_size=2), store=store)
    fingerprint = catalogue_fingerprint(provider.dsp_catalogue(request()))
    with client(provider) as http:
        response = http.post(PAGE_PATH + query.format(fingerprint=fingerprint), json=request())
    assert response.status_code == 404
    document = _validated_error(response)
    assert document["code"] == "not-found"
    assert "etag" not in response.headers and "link" not in response.headers


def test_a_full_last_page_has_no_next_page() -> None:
    provider = DspProvider(
        config(dsp_mount="/dsp", page_size=2), publications=records(*(publication(name) for name in NAMES[:4]))
    )
    fingerprint = catalogue_fingerprint(provider.dsp_catalogue(request()))
    with client(provider) as http:
        last = http.post(f"{PAGE_PATH}?page=1&snapshot={fingerprint}", json=request())
        assert last.status_code == 200 and len(last.json()["dataset"]) == 2
        assert set(links(last)) == {"previous"}
        assert http.post(f"{PAGE_PATH}?page=2&snapshot={fingerprint}", json=request()).status_code == 404


def test_a_changed_catalogue_expires_its_page_references(store: SqlStore) -> None:
    provider = DspProvider(config(dsp_mount="/dsp", page_size=2), store=store)
    with client(provider) as http:
        first = http.post(PAGE_PATH, json=request())
        second_page = links(first)["next"].removeprefix(BASE)
        assert http.post(second_page, json=request()).status_code == 200
        store.save(DspPublicationRecord(dataset=publication("late")))
        expired = http.post(second_page, json=request())
        assert expired.status_code == 404
        assert _validated_error(expired)["code"] == "not-found"
        fresh = http.post(PAGE_PATH, json=request())
        assert fresh.headers["etag"] != first.headers["etag"]
        assert http.post(links(fresh)["next"].removeprefix(BASE), json=request()).status_code == 200


def test_without_a_page_size_the_catalogue_is_one_page_with_an_etag(store: SqlStore) -> None:
    provider = DspProvider(config(dsp_mount="/dsp"), store=store)
    fingerprint = catalogue_fingerprint(provider.dsp_catalogue(request()))
    with client(provider) as http:
        single = http.post(PAGE_PATH, json=request())
        assert single.status_code == 200
        assert len(single.json()["dataset"]) == len(NAMES)
        assert "link" not in single.headers
        assert single.headers["etag"] == f'W/"{fingerprint}"'
        assert fingerprint == catalogue_fingerprint(single.json())
        pinned = http.post(f"{PAGE_PATH}?page=0&snapshot={fingerprint}", json=request())
        assert pinned.status_code == 200 and pinned.json() == single.json()
        assert http.post(f"{PAGE_PATH}?page=1&snapshot={fingerprint}", json=request()).status_code == 404


def test_both_representations_share_the_snapshot_and_page_links() -> None:
    companion = Service(
        "https://provider.example/services/dcat-ap",
        "DCAT-AP",
        "https://provider.example/dcat-ap/",
        (DCAT_AP_MINIMAL_PROFILE, DCAT_AP_3_0_1_PROFILE),
    )
    provider = DspProvider(
        config(dsp_mount="/dsp", page_size=2, dcat_ap_content_negotiation=True),
        publications=records(*(publication(name) for name in NAMES), services=(companion,)),
    )
    with client(provider) as http:
        plain = http.post(PAGE_PATH, json=request())
        second = links(plain)["next"].removeprefix(BASE)
        dsp = http.post(second, json=request())
        dcat = http.post(second, json=request(), headers={"Accept": DCAT_ACCEPT})
    assert dcat.status_code == 200
    assert dcat.headers["content-type"] == DCAT_ACCEPT
    assert dcat.headers["vary"] == dsp.headers["vary"] == "Accept"
    assert dcat.headers["etag"] == dsp.headers["etag"] == plain.headers["etag"]
    assert links(dcat) == {**links(dsp), "profile": config().dcat_ap_profile}
    assert {key: value for key, value in dcat.json().items() if key != "@context"} == {
        key: value for key, value in dsp.json().items() if key != "@context"
    }
    dsp_contract().validate("https://schemas.httk.org/dsp/2025-1/dcat-ap-catalogue.json", dcat.json())


# Licences.


def test_a_licence_is_published_on_the_distribution_only_when_stated() -> None:
    licensed = DspDatasetPublication(publication("a").dataset, offer_id=publication("a").offer_id, license=LICENSE)
    provider = DspProvider(config(), publications=records(licensed, publication("b")))
    datasets = provider.dsp_catalogue(request())["dataset"]
    assert isinstance(datasets, list)
    distributions = [item["distribution"][0] for item in datasets]  # type: ignore[index]
    assert distributions[0]["dct:license"] == {"@id": LICENSE, "@type": "dct:LicenseDocument"}
    assert "dct:license" not in distributions[1]
    assert provider.dsp_dataset(licensed.dataset.id)["distribution"][0]["dct:license"]["@id"] == LICENSE  # type: ignore[index]
    dsp_contract().validate(
        "https://w3id.org/dspace/2025/1/catalog/catalog-schema.json", provider.dsp_catalogue(request())
    )
    dsp_contract().validate("https://schemas.httk.org/dsp/2025-1/dcat-ap-catalogue.json", provider.dcat_catalogue())
    assert (
        DspDatasetPublication.from_obj({"dataset": licensed.dataset, "offer_id": licensed.offer_id, "license": LICENSE})
        == licensed
    )


@pytest.mark.parametrize("value", ["", " ", "licenses/by/4.0", 4])
def test_a_licence_must_be_an_absolute_iri(value: object) -> None:
    with pytest.raises(ValueError, match="license"):
        DspDatasetPublication(publication("a").dataset, license=value)  # type: ignore[arg-type]


# Datasets held at another connector.


def held(
    base: DspDatasetPublication, service_id: str = PARTNER, access_url: str = PARTNER_ENDPOINT
) -> DspDatasetPublication:
    """``base`` republished as held at the connector ``service_id``, reached at ``access_url``."""
    distribution = replace(base.distribution, access_url=access_url)
    return replace(base, dataset=replace(base.dataset, distributions=(distribution,)), access_service_id=service_id)


def partner(
    conforms_to: tuple[str, ...] = (DSP_2025_1_SPECIFICATION,),
    served: tuple[str, ...] | None = None,
    *,
    endpoint: str = PARTNER_ENDPOINT,
    description: str | None = None,
) -> Service:
    return Service(
        PARTNER,
        "Partner connector",
        endpoint,
        conforms_to,
        serves_dataset_ids=(held(TWO).dataset.id,) if served is None else served,
        endpoint_description=description,
    )


def move_one(harness: Harness) -> None:
    """Republish dataset ``one`` as held at the partner connector, keeping ``two`` served here."""
    harness.provider._inline_publications = records(held(ONE), TWO, services=(partner(served=(ONE.dataset.id,)),))


@pytest.mark.parametrize("specification", DSP_2025_1_SPECIFICATIONS)
def test_a_dataset_held_at_another_dsp_connector(specification: str) -> None:
    provider = DspProvider(config(), publications=records(ONE, held(TWO), services=(partner((specification,)),)))
    document = provider.dsp_catalogue(request())
    dsp_contract().validate("https://w3id.org/dspace/2025/1/catalog/catalog-schema.json", document)
    dsp_contract().validate("https://schemas.httk.org/dsp/2025-1/dcat-ap-catalogue.json", provider.dcat_catalogue())
    datasets = {item["@id"]: item for item in document["dataset"]}  # type: ignore[union-attr, index]
    services = {item["@id"]: item for item in document["service"]}  # type: ignore[union-attr, index]
    distribution = datasets[TWO.dataset.id]["distribution"][0]
    assert "dcat:downloadURL" not in distribution
    assert distribution["dcat:accessURL"] == {"@id": PARTNER_ENDPOINT}
    assert distribution["accessService"] == services[PARTNER]
    assert services[PARTNER]["dcat:servesDataset"] == [{"@id": TWO.dataset.id}]
    own = services[config().service_id]
    assert own["dcat:servesDataset"] == [{"@id": ONE.dataset.id}]
    assert datasets[ONE.dataset.id]["distribution"][0]["accessService"] == own
    assert provider.profile.data_service.serves_dataset_ids == (ONE.dataset.id,)


def test_a_held_dataset_is_listed_by_a_provider_of_every_mode() -> None:
    """Catalogue-only and authenticating providers list it alike; only the own service's conformance differs."""
    source = records(ONE, held(TWO), services=(partner(),))
    catalogue_only = DspProvider(config(), publications=source).dsp_catalogue(request())
    authenticating = DspProvider(
        config(), publications=source, authenticator=AnonymousSessions(key=bytes(32))
    ).dsp_catalogue(request())
    for document in (catalogue_only, authenticating):
        assert [item["@id"] for item in document["dataset"]] == [ONE.dataset.id, TWO.dataset.id]  # type: ignore[union-attr, index]


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (records(ONE, held(TWO)), "must name a published catalogue service"),
        (
            records(ONE, held(TWO, "https://partner.example/services/other"), services=(partner(),)),
            "must name a published",
        ),
        (records(ONE, held(TWO), services=(partner((DCAT_AP_3_0_1_PROFILE,)),)), "DSP 2025-1 specification"),
        (
            records(
                ONE,
                held(TWO),
                services=(partner(("https://eclipse-dataspace-protocol-base.github.io/DataspaceProtocol/2024-1/",)),),
            ),
            "DSP 2025-1",
        ),
        (records(ONE, held(TWO), services=(partner(served=(ONE.dataset.id,)),)), "explicitly serve"),
        (records(ONE, held(TWO), services=(replace(partner(), serves_dataset_ids=None),)), "explicitly serve"),
        (
            records(ONE, held(TWO, access_url="https://partner.example/files/two.json"), services=(partner(),)),
            "endpoint URL",
        ),
    ],
)
def test_a_held_dataset_needs_a_listed_dsp_connector_that_serves_it(
    source: tuple[DspPublicationRecord, ...], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _ = DspProvider(config(), publications=source).profile


def test_offers_for_a_held_dataset_are_refused_here() -> None:
    with Harness() as harness:
        harness.provider._inline_publications = records(ONE, held(TWO), services=(partner(),))
        response = harness.client.post(
            "/dsp/2025-1/negotiations/request",
            json=_message(
                "ContractRequestMessage",
                consumerPid="c1",
                callbackAddress=CALLBACK,
                offer={
                    "@id": TWO.offer_id,
                    "@type": "Offer",
                    "target": TWO.dataset.id,
                    "permission": [{"action": "use"}],
                },  # type: ignore[dict-item]
            ),
            headers=_bearer(harness.token()),
        )
        assert response.status_code == 400
        document = _validated_error(response)
        assert document["code"] == "invalid-offer"
        assert document["reason"] == ["offer is negotiated at the dataset's own access service, not at this connector"]
        assert harness.callbacks == []


def test_transfers_of_a_dataset_now_held_elsewhere_are_refused_here() -> None:
    with Harness() as harness:
        token = harness.token()
        _pid, agreement = harness.finalize(token)
        harness.provider._inline_publications = records(held(ONE), TWO, services=(partner(served=(ONE.dataset.id,)),))
        response = harness.transfer(token, agreement)
        assert response.status_code == 400
        assert _validated_error(response)["code"] == "invalid-agreement"


def test_the_data_plane_never_grants_a_dataset_held_elsewhere(tmp_path: Path) -> None:
    with DataHarness(directory=tmp_path) as harness:
        token = harness.token()
        harness.secret_transfer(token)
        credential = harness.credential()
        assert harness.granted(credential)
        moved = held(SECRET, access_url=PARTNER_ENDPOINT)
        harness.provider._inline_publications = records(ONE, moved, services=(partner(served=(SECRET.dataset.id,)),))
        assert not harness.granted(credential)
        granted = harness.client.portal.call(  # type: ignore[union-attr]
            harness.provider.authorize_data_access, credential, SECRET.dataset.id
        )
        assert granted is None


def test_a_licensed_and_a_held_publication_round_trip_through_a_reopened_store(tmp_path: Path) -> None:
    path = tmp_path / "publications.sqlite"
    licensed = DspDatasetPublication(ONE.dataset, offer_id=ONE.offer_id, license=LICENSE)
    moved = held(TWO)
    store = SqlStore(Backend.sqlite(path), entry_records={DspPublicationEntry: DspPublicationRecord})
    for item in records(licensed, moved, services=(partner(),)):
        store.save(item)
    store.close()

    reopened = SqlStore(Backend.sqlite(path), entry_records={DspPublicationEntry: DspPublicationRecord})
    try:
        searcher = reopened.searcher()
        envelope = searcher.variable(DspPublicationRecord)
        values = {
            row.envelope.dataset.dataset.id: row.envelope.dataset
            for row in searcher.results(envelope=envelope)
            if row.envelope.dataset is not None
        }
        assert values == {ONE.dataset.id: licensed, TWO.dataset.id: moved}
        profile = DspProvider(config(), store=reopened).profile
        assert profile.datasets[0].distribution.license == LICENSE
        assert profile.datasets[1].distribution.data_service.id == PARTNER
    finally:
        reopened.close()


def test_serialized_catalogue_lists_the_own_service_first() -> None:
    provider = DspProvider(
        config(), publications=records(held(ONE), TWO, services=(partner(served=(ONE.dataset.id,)),))
    )
    services = serialize_dsp_catalogue(provider.profile)["service"]
    assert [item["@id"] for item in services] == [config().service_id, PARTNER]  # type: ignore[union-attr, index]


def test_withdrawing_every_own_dataset_leaves_an_index_catalogue(tmp_path: Path) -> None:
    """Only a dataset held elsewhere remains: the catalogue lists it, nothing is negotiated or pulled here."""
    held_offer: dict[str, JsonValue] = {
        "@id": TWO.offer_id,
        "@type": "Offer",
        "target": TWO.dataset.id,
        "permission": [{"action": "use"}],
    }
    with Harness() as harness:
        token = harness.token()
        harness.provider._inline_publications = records(ONE, held(TWO), services=(partner(),))
        before = harness.client.post(PAGE_PATH, json=request())
        assert before.status_code == 200
        harness.provider._inline_publications = records(held(TWO), services=(partner(),))
        catalogue = harness.client.post(PAGE_PATH, json=request())
        assert catalogue.status_code == 200, catalogue.text
        assert catalogue.headers["etag"] != before.headers["etag"]
        document = catalogue.json()
        dsp_contract().validate("https://w3id.org/dspace/2025/1/catalog/catalog-schema.json", document)
        assert [item["@id"] for item in document["dataset"]] == [TWO.dataset.id]
        own = next(item for item in document["service"] if item["@id"] == config().service_id)
        assert "dcat:servesDataset" not in own
        dsp_contract().validate(
            "https://schemas.httk.org/dsp/2025-1/dcat-ap-catalogue.json", harness.provider.dcat_catalogue()
        )
        dataset = harness.client.get(f"/dsp/2025-1/catalog/datasets/{TWO.dataset.id}")
        assert dataset.status_code == 200, dataset.text
        assert dataset.json()["distribution"][0]["accessService"]["@id"] == PARTNER
        response = harness.client.post(
            "/dsp/2025-1/negotiations/request",
            json=_message("ContractRequestMessage", consumerPid="c1", callbackAddress=CALLBACK, offer=held_offer),
            headers=_bearer(token),
        )
        assert response.status_code == 400
        assert _validated_error(response)["code"] == "invalid-offer"
    with DataHarness(directory=tmp_path) as data:
        data.secret_transfer(data.token())
        credential = data.credential()
        assert data.granted(credential)
        data.provider._inline_publications = records(held(SECRET), services=(partner(served=(SECRET.dataset.id,)),))
        assert not data.granted(credential)


def test_a_catalogue_only_provider_can_list_only_held_datasets() -> None:
    provider = DspProvider(config(dsp_mount="/dsp"), publications=records(held(TWO), services=(partner(),)))
    with client(provider) as http:
        response = http.post(PAGE_PATH, json=request())
    assert response.status_code == 200, response.text
    services = {item["@id"]: item for item in response.json()["service"]}
    assert "dcat:servesDataset" not in services[config().service_id]
    assert services[PARTNER]["dcat:servesDataset"] == [{"@id": TWO.dataset.id}]
    dsp_contract().validate("https://schemas.httk.org/dsp/2025-1/dcat-ap-catalogue.json", provider.dcat_catalogue())


def test_content_negotiation_over_an_index_catalogue_needs_a_companion_listing_the_held_datasets() -> None:
    """A default companion serves only downloadable datasets, none here, so it neither qualifies nor lists any."""
    profiles = (DCAT_AP_MINIMAL_PROFILE, DCAT_AP_3_0_1_PROFILE)
    default = Service(
        "https://provider.example/services/dcat-ap", "DCAT-AP", "https://provider.example/dcat-ap/", profiles
    )
    source = records(held(TWO), services=(partner(), default))
    listed = DspProvider(config(), publications=source).dsp_catalogue(request())
    assert "dcat:servesDataset" not in next(item for item in listed["service"] if item["@id"] == default.id)  # type: ignore[union-attr]
    with pytest.raises(ValueError, match="qualifying published catalogue service"):
        _ = DspProvider(config(dcat_ap_content_negotiation=True), publications=source).profile
    explicit = replace(default, serves_dataset_ids=(TWO.dataset.id,))
    provider = DspProvider(
        config(dsp_mount="/dsp", dcat_ap_content_negotiation=True),
        publications=records(held(TWO), services=(partner(), explicit)),
    )
    with client(provider) as http:
        dcat = http.post(PAGE_PATH, json=request(), headers={"Accept": DCAT_ACCEPT})
    assert dcat.status_code == 200, dcat.text
    dsp_contract().validate("https://schemas.httk.org/dsp/2025-1/dcat-ap-catalogue.json", dcat.json())


@pytest.mark.parametrize(
    "endpoint", [f"{BASE}/dsp/2025-1", f"{BASE}/dsp/2025-1/", f"{BASE}/dsp", f"{BASE}/dsp/", f"{BASE}/dsp/other"]
)
def test_a_held_dataset_must_not_name_this_providers_own_endpoint(endpoint: str) -> None:
    source = records(ONE, held(TWO, access_url=endpoint), services=(partner(endpoint=endpoint),))
    with pytest.raises(ValueError, match="this provider's DSP endpoint"):
        _ = DspProvider(config(dsp_mount="/dsp"), publications=source).profile


def test_a_sibling_path_of_the_own_endpoint_is_another_connector() -> None:
    endpoint = f"{BASE}/dspx/2025-1"
    source = records(ONE, held(TWO, access_url=endpoint), services=(partner(endpoint=endpoint),))
    profile = DspProvider(config(dsp_mount="/dsp"), publications=source).profile
    assert profile.datasets[1].distribution.access_url == endpoint


def test_a_transfer_is_not_started_for_a_dataset_now_held_elsewhere() -> None:
    with Harness() as harness:
        token = harness.token()
        _pid, agreement = harness.finalize(token)
        pending = harness.transfer(token, agreement, automatic=False)
        assert pending.status_code == 201, pending.text
        transfer = pending.json()["providerPid"]
        move_one(harness)
        callbacks = len(harness.callbacks)
        provider = harness.provider
        with pytest.raises(DspProtocolError) as refusal:
            harness.call(lambda: provider.start_transfer(transfer))
        assert (refusal.value.status_code, refusal.value.code) == (400, "invalid-agreement")
        assert len(harness.callbacks) == callbacks
        assert harness.transfer_state(token, transfer) == "REQUESTED"


def test_a_consumer_resume_is_refused_for_a_dataset_now_held_elsewhere() -> None:
    with Harness() as harness:
        token = harness.token()
        _pid, agreement = harness.finalize(token)
        started = harness.transfer(token, agreement)
        assert started.status_code == 201, started.text
        transfer = started.json()["providerPid"]
        provider = harness.provider
        harness.call(lambda: provider.suspend_transfer(transfer))
        move_one(harness)
        callbacks = len(harness.callbacks)
        resume = _message("TransferStartMessage", providerPid=transfer, consumerPid="t1")
        refused = harness.client.post(f"/dsp/2025-1/transfers/{transfer}/start", json=resume, headers=_bearer(token))
        assert refused.status_code == 400, refused.text
        assert _validated_error(refused)["code"] == "invalid-agreement"
        harness.drain()
        assert harness.transfer_state(token, transfer) == "SUSPENDED"
        assert len(harness.callbacks) == callbacks


def test_an_agreement_for_a_dataset_now_held_elsewhere_is_neither_sent_nor_verified() -> None:
    with Harness() as harness:
        token = harness.token()
        pending = harness.negotiate(token, automatic=False)
        agreed = harness.negotiate(token, "c2")
        move_one(harness)
        provider = harness.provider
        with pytest.raises(DspProtocolError) as refusal:
            harness.call(lambda: provider.send_agreement(pending))
        assert (refusal.value.status_code, refusal.value.code) == (400, "invalid-offer")
        assert harness.negotiation_state(token, pending) == "TERMINATED"
        callbacks = len(harness.callbacks)
        verification = harness.client.post(
            f"/dsp/2025-1/negotiations/{agreed}/agreement/verification",
            json=_message("ContractAgreementVerificationMessage", providerPid=agreed, consumerPid="c2"),
            headers=_bearer(token),
        )
        assert verification.status_code == 400
        assert _validated_error(verification)["code"] == "invalid-agreement"
        harness.drain()
        assert harness.negotiation_state(token, agreed) == "AGREED"
        assert len(harness.callbacks) == callbacks


@pytest.mark.parametrize("description", [None, "https://partner.example/dsp/openapi.yaml"])
def test_a_held_dataset_is_served_by_the_dataset_endpoint(description: str | None) -> None:
    service = partner(description=description)
    provider = DspProvider(config(dsp_mount="/dsp"), publications=records(ONE, held(TWO), services=(service,)))
    with client(provider) as http:
        response = http.get(f"/dsp/2025-1/catalog/datasets/{TWO.dataset.id}")
    assert response.status_code == 200, response.text
    access = response.json()["distribution"][0]["accessService"]
    assert access["@id"] == PARTNER
    if description is None:
        assert "endpointDescription" not in access
    else:
        assert access["endpointDescription"] == {"@id": description}


@pytest.mark.parametrize("with_license", [True, False])
def test_a_store_saved_before_the_license_field_refuses_to_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_license: bool
) -> None:
    """A stored record layout without ``license`` is another schema, which ``upgrade=True`` refuses too.

    The control saves through stand-ins with every current field, which reopen with the real records.
    """
    names = ["dataset", "offer_id", "access_service_id", *(["license"] if with_license else [])]
    publication_fields = [("dataset", DatasetRecord), *((name, str | None, field(default=None)) for name in names[1:])]
    old_publication = make_dataclass(
        "DspDatasetPublication",
        publication_fields,
        frozen=True,
        namespace={"__httk_storage__": DspDatasetPublication.__httk_storage__},
    )
    old_record = make_dataclass(
        "DspPublicationRecord",
        [
            ("dataset", old_publication | None, field(default=None)),
            ("service", ServiceRecord | None, field(default=None)),
        ],
        frozen=True,
        namespace={"__httk_storage__": DspPublicationRecord.__httk_storage__},
    )
    path = tmp_path / "publications.sqlite"
    with monkeypatch.context() as patch:
        patch.setattr(dsp_config, "DspPublicationRecord", old_record)
        store = SqlStore(Backend.sqlite(path), entry_records={DspPublicationEntry: old_record})
        store.save(old_record(dataset=old_publication(DatasetRecord.from_obj(ONE.dataset), ONE.offer_id)))
        store.close()
    for upgrade in (False, True):
        if with_license:
            reopened = SqlStore(
                Backend.sqlite(path), entry_records={DspPublicationEntry: DspPublicationRecord}, upgrade=upgrade
            )
            reopened.close()
        else:
            with pytest.raises(StorageLayoutUpgradeRequiredError):
                SqlStore(
                    Backend.sqlite(path), entry_records={DspPublicationEntry: DspPublicationRecord}, upgrade=upgrade
                )
