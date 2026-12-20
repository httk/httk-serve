"""Validation-only DSP provider fixture and timing controls for the Eclipse DSP TCK."""

import asyncio
import os
from pathlib import Path

import uvicorn
from httk.core import Dataset, DatasetDistribution
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from httk.serve import ASGIAppMount, compose_asgi_apps
from httk.serve.dsp import (
    DSP_CONTEXT,
    EU_FILE_TYPE_CSV,
    CallbackSender,
    DspDatasetPublication,
    DspProvider,
    DspProviderConfig,
    DspPublicationRecord,
    SingleProcessMemoryStateHandler,
    create_data_plane_app,
    create_dsp_app,
)
from httk.serve.http import AnonymousSessions, create_anonymous_session_app, create_file_map_app
from httk.serve.http.webhook import PinnedHttpsJsonPoster
from httk.serve.jsondata import JsonValue

BASE = "https://localhost:8000"
CALLBACK = "https://localhost:8443"
PARTICIPANT = BASE + "/participants/provider"
SCENARIOS = tuple(
    line
    for line in Path(__file__).with_name("scenarios.txt").read_text().splitlines()
    if line and not line.startswith("#")
)
HELD_REQUESTS = {"CN:02-02", "TP:02-05", "TP:03-01", "TP:03-02"}
"""Scenarios that inspect ``REQUESTED`` before a provider callback, so automatic progression is held."""
AUTHORIZATION_PROPERTY = "dataspacetck.dsp.connector.http.headers.authorization"
CONTROL_PREFIX = "/_tck/scenario/"


def _dataset(slug: str, title: str, access_url: str) -> Dataset:
    return Dataset(
        id=f"{BASE}/datasets/{slug}",
        title=title,
        description=f"The {title.lower()} of the DSP TCK fixture.",
        publisher_id=PARTICIPANT,
        publisher_name="httk DSP TCK fixture",
        distributions=(DatasetDistribution(access_url=access_url),),
    )


def create_app(
    directory: Path, sessions: AnonymousSessions, callback_sender: CallbackSender
) -> tuple[Starlette, DspProvider]:
    """Compose the file, data-plane, session and DSP applications of the fixture provider.

    :param directory: Directory receiving the fixture's data files.
    :param sessions: Anonymous-session issuer authenticating DSP consumers.
    :param callback_sender: Callback transport of the provider.
    :return: The composed application and its provider.
    """
    (directory / "dataset1.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (directory / "protected.csv").write_text("a,b\n3,4\n", encoding="utf-8")
    config = DspProviderConfig(
        public_base_url=BASE,
        dsp_mount="/dsp",
        service_id=BASE + "/services/dsp",
        service_title="httk DSP TCK fixture service",
        participant_id=PARTICIPANT,
        catalog_id=BASE + "/catalogues/tck",
        catalog_title="httk DSP TCK fixture catalogue",
        catalog_description="One public and one negotiated-access CSV dataset.",
    )
    provider = DspProvider(
        config,
        publications=(
            DspPublicationRecord(
                dataset=DspDatasetPublication(dataset=_dataset("dataset1", "Public CSV", "/files/dataset1.csv"))
            ),
            DspPublicationRecord(
                dataset=DspDatasetPublication(
                    dataset=_dataset("protected", "Negotiated-access CSV", "/data/protected.csv"),
                    access_service_id=config.service_id,
                )
            ),
        ),
        authenticator=sessions,
        # One server process, whose agreement prepare_app seeds through the Python API before serving.
        state=SingleProcessMemoryStateHandler(),
        callback_sender=callback_sender,
        utc_clock=sessions.clock,
        # The TCK's callback listener is https://localhost:8443, a loopback address.
        allow_private_callback_addresses=True,
    )
    app = compose_asgi_apps(
        [
            ASGIAppMount("/files", create_file_map_app({"/dataset1.csv": directory / "dataset1.csv"})),
            ASGIAppMount(
                "/data",
                create_data_plane_app(
                    provider, {"/protected.csv": (BASE + "/datasets/protected", directory / "protected.csv")}
                ),
            ),
            ASGIAppMount(
                "/dsp", create_dsp_app(provider, endpoints={"session": create_anonymous_session_app(sessions)})
            ),
        ]
    )
    return app, provider


async def prepare_app(directory: Path) -> ASGIApp:
    """Seed a finalized agreement, write the TCK configuration, then enable real TLS callbacks.

    One anonymous session token, issued by the fixture's own session issuer, is the
    TCK's ``Authorization`` value; the fixture agreement is negotiated by that
    session through the provider's real negotiation methods, so the TCK may
    transfer under it.

    :param directory: Directory receiving the generated TCK configuration and data files.
    :return: The provider application wrapped in validation-only timing controls.
    """
    callbacks: list[dict[str, JsonValue]] = []
    seeding = True
    transport = PinnedHttpsJsonPoster(allow_private_addresses=True)

    async def sender(url: str, document: dict[str, JsonValue]) -> int:
        if seeding:
            callbacks.append(document)
            return 204
        if not url.startswith(CALLBACK + "/"):
            raise ValueError("TCK callbacks must use the fixed local TLS listener")
        return await transport(url, document)

    sessions = AnonymousSessions()
    app, provider = create_app(directory, sessions, sender)
    authorization = f"Bearer {sessions.issue()}"
    identity = sessions.authenticate(authorization)
    assert identity is not None
    consumer = identity.party
    dataset = BASE + "/datasets/dataset1"
    request: dict[str, object] = {
        "@context": [DSP_CONTEXT],
        "@type": "ContractRequestMessage",
        "consumerPid": "tck-fixture",
        "callbackAddress": CALLBACK,
        "offer": {"@id": dataset + "#offer", "@type": "Offer", "target": dataset, "permission": [{"action": "use"}]},
    }
    negotiation = await provider.request_negotiation(
        request, consumer=consumer, consumer_expires_at=identity.expires_at
    )
    await provider.drain_automatic()
    provider_pid = str(negotiation["providerPid"])
    agreement = callbacks[0]["agreement"]
    assert isinstance(agreement, dict)
    await provider.verify_agreement(
        provider_pid,
        {
            "@context": [DSP_CONTEXT],
            "@type": "ContractAgreementVerificationMessage",
            "providerPid": provider_pid,
            "consumerPid": "tck-fixture",
        },
        consumer=consumer,
    )
    await provider.drain_automatic()
    assert (await provider.get_negotiation(provider_pid, consumer=consumer))["state"] == "FINALIZED"
    seeding = False
    template = Path(__file__).resolve().parents[2].joinpath("tck.properties").read_text()
    placeholder = f"{AUTHORIZATION_PROPERTY}={{}}\n"
    assert template.count(placeholder) == 1
    config = template.replace(placeholder, f"{AUTHORIZATION_PROPERTY}={authorization}\n")
    for scenario in SCENARIOS:
        key = scenario.replace(":", "_").replace("-", "_")
        if scenario.startswith("CN:"):
            config += f"\n{key}_DATASETID={dataset}\n{key}_OFFERID={dataset}#offer\n"
        elif scenario.startswith("TP:"):
            config += f"\n{key}_AGREEMENTID={agreement['@id']}\n{key}_FORMAT={EU_FILE_TYPE_CSV}\n"
    (directory / "tck.properties").write_text(config)
    (directory / "tck.properties.redacted").write_text(config.replace(authorization, "Bearer <redacted>"))

    async def controlled_app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].startswith(CONTROL_PREFIX):
            scenario = scope["path"].removeprefix(CONTROL_PREFIX)
            if scope["method"] != "POST" or scenario not in SCENARIOS:
                await Response(status_code=404)(scope, receive, send)
                return
            await provider.drain_automatic()
            provider.automatic_progression = scenario not in HELD_REQUESTS
            await Response(status_code=204)(scope, receive, send)
            return
        await app(scope, receive, send)

    return controlled_app


async def main() -> None:
    """Serve the fixture over verified TLS, bound to loopback only."""
    directory = Path(os.environ["TCK_LOG_DIR"])
    app = await prepare_app(directory)
    await uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=8000,
            ssl_certfile=str(directory / "tls.crt"),
            ssl_keyfile=str(directory / "tls.key"),
        )
    ).serve()


if __name__ == "__main__":
    asyncio.run(main())
