"""Run a small inline DSP provider advertising two public datasets.

Consumers negotiate and transfer under anonymous sessions: a client obtains a
bearer token with ``POST /dsp/session`` and sends it as ``Authorization: Bearer
<token>`` on every negotiation and transfer request. Running this script serves
the provider at ``/dsp`` (the configured ``dsp_mount``) with two uvicorn worker
processes, which share the DSP state and the session key through a
``DspStateManager``. For a durable, live catalogue backed by ``SqlStore``, see
``examples/dsp_store_catalogue/server.py``.
"""

from pathlib import Path

import uvicorn
from httk.core import Dataset, DatasetDistribution
from starlette.applications import Starlette

from httk.serve import ASGIAppMount, compose_asgi_apps
from httk.serve.dsp import (
    DspDatasetPublication,
    DspProvider,
    DspProviderConfig,
    DspPublicationRecord,
    DspStateManager,
    MultiprocessMemoryStateHandler,
    create_dsp_app,
)
from httk.serve.http import AnonymousSessions, create_anonymous_session_app

HTTK_EXAMPLE_NO_AUTORUN = True

PUBLISHER_ID = "https://provider.example/participants/provider"


def publication(slug: str, title: str) -> DspDatasetPublication:
    """Build one inline JSON publication."""
    return DspDatasetPublication(
        dataset=Dataset(
            id=f"https://provider.example/datasets/{slug}",
            title=title,
            description=f"The {title.lower()} demonstration dataset.",
            publisher_id=PUBLISHER_ID,
            publisher_name="Example Provider",
            distributions=(DatasetDistribution(access_url=f"https://provider.example/data/{slug}.json"),),
        ),
    )


config = DspProviderConfig(
    public_base_url="https://provider.example",
    service_id="https://provider.example/dsp/services/example",
    service_title="Example DSP data service",
    participant_id=PUBLISHER_ID,
    catalog_id="https://provider.example/catalogs/example",
    catalog_title="Example materials catalogue",
    catalog_description="Two example JSON datasets.",
)


def create_app() -> Starlette:
    """Build the application of one worker process, sharing the state and session key of the DspStateManager."""
    # Every worker must accept the tokens any worker issued: the manager shares the key.
    sessions = AnonymousSessions(
        key=MultiprocessMemoryStateHandler.from_environment().shared_secret("anonymous-sessions")
    )
    # Without an authenticator the provider would be catalogue-only: discovery and
    # the catalogue, but no negotiation or transfer. With one, its state defaults to
    # the manager's, through a MultiprocessMemoryStateHandler.
    provider = DspProvider(
        config,
        publications=(
            DspPublicationRecord(dataset=publication("structures", "Crystal structures")),
            DspPublicationRecord(dataset=publication("calculations", "Example calculations")),
        ),
        authenticator=sessions,
    )
    dsp_app = create_dsp_app(provider, endpoints={"session": create_anonymous_session_app(sessions)})
    return compose_asgi_apps([ASGIAppMount("/dsp", dsp_app)])


if __name__ == "__main__":
    # The manager runs beside the workers, which connect to it at their application startup.
    with DspStateManager():
        uvicorn.run(
            "dsp_provider:create_app",
            factory=True,
            workers=2,
            app_dir=str(Path(__file__).parent),
            host="127.0.0.1",
            port=8080,
        )
