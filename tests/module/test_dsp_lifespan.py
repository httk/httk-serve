"""The DSP state handler a provider defaults to, and how the application lifespan opens, guards and closes it."""

import asyncio
from collections.abc import Iterator

import pytest
from starlette.testclient import TestClient
from test_dsp_config import PartyAuthenticator, as_party, config
from test_dsp_identity import ALICE, ONE, _negotiation_request

from httk.serve.dsp import (
    DSP_CONTEXT,
    DspProvider,
    DspPublicationRecord,
    DspStateHandler,
    DspStateManager,
    MultiprocessMemoryStateHandler,
    SingleProcessMemoryStateHandler,
    create_dsp_app,
    multiprocess,
)
from httk.serve.dsp.multiprocess import DSP_STATE_MANAGER_VARIABLE
from httk.serve.http import AnonymousSessions, create_anonymous_session_app

BASE = "https://provider.example"


@pytest.fixture
def manager() -> Iterator[DspStateManager]:
    """Run a DSP state manager, which exports its directory."""
    with DspStateManager() as manager:
        yield manager


@pytest.fixture(autouse=True)
def no_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test outside any manager, with no shared-secret error recorded."""
    monkeypatch.delenv(DSP_STATE_MANAGER_VARIABLE, raising=False)
    monkeypatch.setattr(multiprocess, "_secret_errors", [])


def _provider(**options: object) -> DspProvider:
    """An automatic-progression-free provider of dataset ``one`` with the given constructor options."""
    return DspProvider(
        config(),
        publications=(DspPublicationRecord(dataset=ONE),),
        automatic_progression=False,
        **options,  # type: ignore[arg-type]
    )


def _start_fails(provider: DspProvider, match: str) -> None:
    """Require the application's startup to fail with ``match``, leaving the provider with no running application."""
    with pytest.raises(RuntimeError, match=match), TestClient(create_dsp_app(provider), base_url=BASE):
        pass
    assert provider._running_applications == provider._stopping_applications == 0


class Counting(SingleProcessMemoryStateHandler):
    """A single-process handler recording its openings and closings, whose retirements may wait for a gate."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []
        self.retiring = asyncio.Event()
        self.gate: asyncio.Event | None = None

    async def open(self) -> None:
        self.calls.append("open")

    async def close(self) -> None:
        self.calls.append("close")

    async def retire(self, worker: str) -> None:
        self.retiring.set()
        if self.gate is not None:
            await self.gate.wait()
        await super().retire(worker)


def _owned(monkeypatch: pytest.MonkeyPatch, handler: DspStateHandler) -> DspProvider:
    """A provider with an authenticator whose default handler, which it owns, is ``handler``."""
    monkeypatch.setattr(MultiprocessMemoryStateHandler, "from_environment", lambda: handler)
    provider = _provider(authenticator=PartyAuthenticator())
    assert provider._state is handler
    return provider


async def _negotiate(provider: DspProvider, consumer_pid: str = "c1") -> str:
    """Request one negotiation as Alice through the Python API, returning its ``providerPid``."""
    created = await provider.request_negotiation(_negotiation_request(consumer_pid), consumer=ALICE)
    return str(created["providerPid"])


def test_a_provider_with_an_authenticator_defaults_to_the_multiprocess_handler() -> None:
    state = _provider(authenticator=PartyAuthenticator())._state
    assert isinstance(state, MultiprocessMemoryStateHandler)
    assert isinstance(_provider()._state, SingleProcessMemoryStateHandler)


def test_the_session_key_is_generated_only_without_a_key() -> None:
    assert AnonymousSessions().key_is_generated
    assert not AnonymousSessions(key=bytes(32)).key_is_generated


def test_every_start_opens_an_owned_handler_and_the_last_shutdown_closes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    state = Counting()
    provider = _owned(monkeypatch, state)
    first, second = create_dsp_app(provider), create_dsp_app(provider)

    async def serve() -> None:
        async with first.router.lifespan_context(first):
            async with second.router.lifespan_context(second):
                assert state.calls == ["open", "open"]
            assert state.calls == ["open", "open"]
        assert state.calls == ["open", "open", "close"]
        async with first.router.lifespan_context(first):  # a later start reopens it
            await _negotiate(provider)
        assert state.calls == ["open", "open", "close", "open", "close"]

    asyncio.run(serve())


def test_a_supplied_handler_is_opened_but_never_closed() -> None:
    state = Counting()
    app = create_dsp_app(_provider(authenticator=PartyAuthenticator(), state=state))

    async def serve() -> None:
        async with app.router.lifespan_context(app):
            pass

    asyncio.run(serve())
    assert state.calls == ["open"]


def test_an_application_starting_while_the_last_one_stops_keeps_the_handler_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = Counting()
    provider = _owned(monkeypatch, state)
    first, second = create_dsp_app(provider), create_dsp_app(provider)

    async def overlap() -> None:
        state.gate = asyncio.Event()
        stopping = first.router.lifespan_context(first)
        await stopping.__aenter__()
        stop = asyncio.create_task(stopping.__aexit__(None, None, None))
        await state.retiring.wait()  # the first application's shutdown retires its worker, the last running
        starting = second.router.lifespan_context(second)
        start = asyncio.create_task(starting.__aenter__())
        await asyncio.sleep(0)  # the second application starts, and waits behind the same retirement
        assert provider._running_applications == 2
        state.gate.set()
        await stop
        await start
        assert state.calls == ["open", "open"]  # the second application runs on an open handler
        await _negotiate(provider)
        await starting.__aexit__(None, None, None)
        assert state.calls == ["open", "open", "close"]

    asyncio.run(overlap())


@pytest.mark.usefixtures("manager")
def test_the_default_handler_serves_a_negotiation_whose_state_the_manager_holds() -> None:
    provider = _provider(authenticator=PartyAuthenticator())
    with TestClient(create_dsp_app(provider), base_url=BASE) as client:
        created = client.post("/2025-1/negotiations/request", json=_negotiation_request(), headers=as_party("alice"))
        assert created.status_code == 201, created.text
        pid = created.json()["providerPid"]
        assert client.get(f"/2025-1/negotiations/{pid}", headers=as_party("alice")).json()["state"] == "REQUESTED"

    async def read() -> tuple[str, str]:
        other = MultiprocessMemoryStateHandler.from_environment()  # another worker's
        await other.open()
        try:
            record = await other.negotiation(pid)
        finally:
            await other.close()
        return record.consumer, record.state

    assert asyncio.run(read()) == (ALICE, "REQUESTED")
    # The shutdown closed the provider's handler; the state stays in the manager.
    with pytest.raises(RuntimeError, match="lifespan must run"):
        asyncio.run(provider.get_negotiation(pid, consumer=ALICE))
    # The next lifespan opens the handler again.
    with TestClient(create_dsp_app(provider), base_url=BASE) as client:
        assert client.get(f"/2025-1/negotiations/{pid}", headers=as_party("alice")).json()["state"] == "REQUESTED"


@pytest.mark.usefixtures("manager")
def test_a_supplied_handler_keeps_serving_another_provider_after_one_stops() -> None:
    state = MultiprocessMemoryStateHandler.from_environment()
    stopping = _provider(authenticator=PartyAuthenticator(), state=state)
    running = _provider(authenticator=PartyAuthenticator(), state=state)
    with TestClient(create_dsp_app(running), base_url=BASE) as client:
        with TestClient(create_dsp_app(stopping), base_url=BASE):
            pass
        created = client.post("/2025-1/negotiations/request", json=_negotiation_request(), headers=as_party("alice"))
        assert created.status_code == 201, created.text
    asyncio.run(state.close())


@pytest.mark.usefixtures("manager")
def test_a_manager_serves_the_state_of_one_provider_only() -> None:
    other = _provider(authenticator=PartyAuthenticator())
    with TestClient(create_dsp_app(_provider(authenticator=PartyAuthenticator())), base_url=BASE):
        provider = DspProvider(
            config(service_id="https://provider.example/services/two"),
            publications=(DspPublicationRecord(dataset=ONE),),
            authenticator=PartyAuthenticator(),
        )
        _start_fails(
            provider,
            "services/one'; serve each authenticated provider from a server of its own, with its own DspStateManager",
        )
        # The same provider, in another worker, shares it.
        with TestClient(create_dsp_app(other), base_url=BASE):
            pass


def test_a_single_process_handler_serves_the_state_of_one_provider_only() -> None:
    state = SingleProcessMemoryStateHandler()
    app = create_dsp_app(_provider(authenticator=PartyAuthenticator(), state=state))
    provider = DspProvider(
        config(service_id="https://provider.example/services/two"),
        publications=(DspPublicationRecord(dataset=ONE),),
        authenticator=PartyAuthenticator(),
        state=state,
    )

    async def serve() -> None:
        async with app.router.lifespan_context(app):
            other = create_dsp_app(provider)
            with pytest.raises(RuntimeError, match="give each provider a state handler of its own"):
                async with other.router.lifespan_context(other):
                    pass

    asyncio.run(serve())


def test_without_a_manager_the_application_does_not_start() -> None:
    provider = _provider(authenticator=PartyAuthenticator())
    _start_fails(provider, f"{DSP_STATE_MANAGER_VARIABLE} is not set.*SingleProcessMemoryStateHandler")


def test_without_the_lifespan_the_default_handler_refuses_library_use() -> None:
    provider = _provider(authenticator=PartyAuthenticator())
    with pytest.raises(RuntimeError, match="lifespan must run: compose the application with compose_asgi_apps"):
        asyncio.run(provider.request_negotiation(_negotiation_request(), consumer=ALICE))


def test_a_single_process_handler_refuses_to_start_in_a_worker_among_several(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DSP_STATE_MANAGER_VARIABLE, "/nonexistent")
    provider = _provider(authenticator=PartyAuthenticator(), state=SingleProcessMemoryStateHandler())
    _start_fails(provider, "SingleProcessMemoryStateHandler.*default MultiprocessMemoryStateHandler")
    # A catalogue-only provider holds no process state to share.
    with TestClient(create_dsp_app(_provider()), base_url=BASE) as client:
        assert client.get("/.well-known/dspace-version").status_code == 200


@pytest.mark.usefixtures("manager")
def test_a_shared_secret_that_could_not_be_read_stops_the_startup() -> None:
    state = MultiprocessMemoryStateHandler.from_environment()
    sessions = AnonymousSessions(key=state.shared_secret("unknown"))
    _start_fails(_provider(authenticator=sessions, state=state), "cannot read the DSP shared secret 'unknown'")


@pytest.mark.usefixtures("manager")
def test_a_session_key_of_the_worker_s_own_stops_the_startup() -> None:
    provider = _provider(authenticator=AnonymousSessions())
    _start_fails(provider, r'from_environment\(\)\.shared_secret\("anonymous-sessions"\)')
    state = provider._state
    assert isinstance(state, MultiprocessMemoryStateHandler)
    assert state._executor is None and state._connecting is None  # opened, then closed by the failed start
    # The remedy: the key the manager shares.
    sessions = AnonymousSessions(
        key=MultiprocessMemoryStateHandler.from_environment().shared_secret("anonymous-sessions")
    )
    provider = _provider(authenticator=sessions)
    app = create_dsp_app(provider, endpoints={"session": create_anonymous_session_app(sessions)})
    with TestClient(app, base_url=BASE) as client:
        assert client.post("/session").status_code == 200


def test_a_catalogue_only_provider_serves_without_a_manager() -> None:
    with TestClient(create_dsp_app(_provider()), base_url=BASE) as client:
        catalogue = client.post(
            "/2025-1/catalog/request", json={"@context": [DSP_CONTEXT], "@type": "CatalogRequestMessage"}
        )
        assert catalogue.status_code == 200
