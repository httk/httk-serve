"""Execute the DSP examples and drive their applications in process.

The generic example smoke test runs only ``examples/optimade``; these tests load
the DSP examples as modules (their ``__main__`` blocks stay unrun) and exercise
discovery, the session endpoint and a session-bound negotiation request.
"""

import runpy
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from httk.serve.dsp import DSP_CONTEXT, DspProvider
from httk.serve.http import ANONYMOUS_SESSION_PROTOCOL

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def _load(relative: str) -> dict[str, object]:
    return runpy.run_path(str(EXAMPLES / relative), run_name="httk_dsp_example")


def _exercise(client: TestClient, provider: DspProvider, root: str) -> None:
    """Discover the provider, obtain a session token and open one negotiation with it."""
    # No callbacks leave the process: progression is driven by hand, if at all.
    provider.automatic_progression = False
    discovery = client.get(f"{root}/.well-known/dspace-version")
    assert discovery.status_code == 200
    (entry,) = discovery.json()["protocolVersions"]
    assert entry["auth"]["protocol"] == ANONYMOUS_SESSION_PROTOCOL
    catalogue = client.post(
        f"{root}/2025-1/catalog/request", json={"@context": [DSP_CONTEXT], "@type": "CatalogRequestMessage"}
    )
    assert catalogue.status_code == 200
    dataset = catalogue.json()["dataset"][0]
    offer = {**dataset["hasPolicy"][0], "target": dataset["@id"]}
    request = {
        "@context": [DSP_CONTEXT],
        "@type": "ContractRequestMessage",
        "consumerPid": "consumer-1",
        "callbackAddress": "https://consumer.example/callback",
        "offer": offer,
    }
    refused = client.post(f"{root}/2025-1/negotiations/request", json=request)
    assert refused.status_code == 401
    assert refused.headers["www-authenticate"].startswith("Bearer ")
    issued = client.post(f"{root}/session")
    assert issued.status_code == 200
    token = issued.json()["access_token"]
    created = client.post(
        f"{root}/2025-1/negotiations/request", json=request, headers={"Authorization": f"Bearer {token}"}
    )
    assert created.status_code == 201, created.text
    pid = created.json()["providerPid"]
    state = client.get(f"{root}/2025-1/negotiations/{pid}", headers={"Authorization": f"Bearer {token}"})
    assert state.json()["state"] == "REQUESTED"
    other = client.post(f"{root}/session").json()["access_token"]
    foreign = client.get(f"{root}/2025-1/negotiations/{pid}", headers={"Authorization": f"Bearer {other}"})
    assert foreign.status_code == 404


def test_inline_provider_example_serves_session_bound_negotiation() -> None:
    namespace = _load("dsp_provider.py")
    provider = namespace["provider"]
    assert isinstance(provider, DspProvider)
    with TestClient(namespace["app"], base_url="https://provider.example") as client:  # type: ignore[arg-type]
        _exercise(client, provider, "")


def test_store_catalogue_example_serves_files_catalogue_and_sessions() -> None:
    pytest.importorskip("sqlalchemy")
    source = (EXAMPLES / "dsp_store_catalogue" / "server.py").read_text(encoding="utf-8")
    assert "HTTK_EXAMPLE_NO_AUTORUN = True" in source
    namespace = _load("dsp_store_catalogue/server.py")
    provider = namespace["provider"]
    assert isinstance(provider, DspProvider)
    with TestClient(namespace["app"], base_url="https://provider.example") as client:  # type: ignore[arg-type]
        assert client.get("/files/dataset1.csv").status_code == 200
        assert client.get("/dcat-ap/catalogue/").status_code == 200
        _exercise(client, provider, "/dsp")
