"""Run a small inline DSP provider advertising two public datasets.

Consumers negotiate and transfer under anonymous sessions: a client obtains a
bearer token with ``POST /dsp/session`` and sends it as ``Authorization: Bearer
<token>`` on every negotiation and transfer request. Mount ``app`` at
``/dsp`` (the configured ``dsp_mount``). For a durable, live catalogue backed
by ``SqlStore``, see ``examples/dsp_store_catalogue/server.py``.
"""

from httk.core import Dataset, DatasetDistribution

from httk.serve.dsp import (
    DspDatasetPublication,
    DspProvider,
    DspProviderConfig,
    DspPublicationRecord,
    create_dsp_app,
)
from httk.serve.http import AnonymousSessions, create_anonymous_session_app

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

# Without an authenticator the provider would be catalogue-only: discovery and
# the catalogue, but no negotiation or transfer.
sessions = AnonymousSessions()
provider = DspProvider(
    config,
    publications=(
        DspPublicationRecord(dataset=publication("structures", "Crystal structures")),
        DspPublicationRecord(dataset=publication("calculations", "Example calculations")),
    ),
    authenticator=sessions,
)
app = create_dsp_app(provider, endpoints={"session": create_anonymous_session_app(sessions)})
