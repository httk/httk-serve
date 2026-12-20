"""Execute the DSP examples and drive their applications in process.

The generic example smoke test runs only ``examples/optimade``; these tests load
the DSP examples as modules (their ``__main__`` blocks stay unrun), build their
worker application inside a ``DspStateManager`` as their ``__main__`` blocks do,
and exercise discovery, the session endpoint and a session-bound negotiation
request, whose state the manager holds.
"""

import asyncio
import runpy
from collections.abc import Iterator

import pytest
from conftest import REPO_ROOT
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient

from httk.serve.dsp import DSP_CONTEXT, DspProvider, DspStateManager, MultiprocessMemoryStateHandler, multiprocess
from httk.serve.http import ANONYMOUS_SESSION_PROTOCOL

EXAMPLES = REPO_ROOT / "examples"


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> Iterator[DspStateManager]:
    """Run a DSP state manager, as an example's ``__main__`` block does, with no shared-secret error recorded."""
    monkeypatch.setattr(multiprocess, "_secret_errors", [])
    with DspStateManager() as manager:
        yield manager


def _app(relative: str) -> tuple[Starlette, DspProvider]:
    """Build an example's worker application, as uvicorn does with its factory, and find its provider."""
    factory = runpy.run_path(str(EXAMPLES / relative), run_name="httk_dsp_example")["create_app"]
    assert callable(factory)
    app = factory()
    assert isinstance(app, Starlette)
    (dsp,) = (route.app for route in app.routes if isinstance(route, Mount) and route.path == "/dsp")
    provider = dsp.app.state.dsp_provider  # type: ignore[attr-defined]  # the composition wraps each child
    assert isinstance(provider, DspProvider)
    return app, provider


def _held_by_manager(provider_pid: str) -> str:
    """Return the state of a negotiation as another worker's handler reads it from the manager."""

    async def read() -> str:
        handler = MultiprocessMemoryStateHandler.from_environment()
        await handler.open()
        try:
            return (await handler.negotiation(provider_pid)).state
        finally:
            await handler.close()

    return asyncio.run(read())


def _exercise(client: TestClient, provider: DspProvider, root: str) -> str:
    """Discover the provider, obtain a session token and open one negotiation with it; return its ``providerPid``."""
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
    return pid


@pytest.mark.usefixtures("manager")
def test_inline_provider_example_serves_session_bound_negotiation() -> None:
    assert "HTTK_EXAMPLE_NO_AUTORUN = True" in (EXAMPLES / "dsp_provider.py").read_text(encoding="utf-8")
    app, provider = _app("dsp_provider.py")
    with TestClient(app, base_url="https://provider.example") as client:
        pid = _exercise(client, provider, "/dsp")
    assert _held_by_manager(pid) == "REQUESTED"


@pytest.mark.usefixtures("manager")
def test_store_catalogue_example_serves_files_catalogue_and_sessions() -> None:
    pytest.importorskip("sqlalchemy")
    source = (EXAMPLES / "dsp_store_catalogue" / "server.py").read_text(encoding="utf-8")
    assert "HTTK_EXAMPLE_NO_AUTORUN = True" in source
    app, provider = _app("dsp_store_catalogue/server.py")
    with TestClient(app, base_url="https://provider.example") as client:
        assert client.get("/files/dataset1.csv").status_code == 200
        assert client.get("/dcat-ap/catalogue/").status_code == 200
        pid = _exercise(client, provider, "/dsp")
    assert _held_by_manager(pid) == "REQUESTED"
