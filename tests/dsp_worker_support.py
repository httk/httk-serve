"""A DSP provider served by three uvicorn worker processes sharing one ``DspStateManager``.

``python -m dsp_worker_support STORE [MAX_REQUESTS]`` creates the agreement store
at ``STORE``, starts the manager, prints ``manager <directory> <pid>`` and serves
``create_app`` on a free loopback port, which uvicorn logs; it stops, as for
``SIGTERM``, when its standard input reaches end of file, so that a test process
that dies leaves no server behind. Every response
carries the serving worker's pid in ``x-worker-pid``, and so does every callback,
which :func:`send` posts over plain HTTP to the test's receiver at the address
the consumer gave as ``https``.
"""

import asyncio
import http.client
import json
import logging
import os
import signal
import sys
import threading
from collections.abc import Sequence
from datetime import timedelta
from urllib.parse import urlsplit

import uvicorn
from httk.store import Backend, SqlStore
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from test_dsp_config import Party, config, party, publication

from httk.serve import ASGIAppMount, compose_asgi_apps
from httk.serve.dsp import (
    DspAgreementEntry,
    DspAgreementRecord,
    DspProvider,
    DspPublicationRecord,
    DspStateManager,
    JsonValue,
    MultiprocessMemoryStateHandler,
    create_dsp_app,
)
from httk.serve.http import AnonymousSessions, create_anonymous_session_app
from httk.serve.http.sessions import SessionChallenge, SessionIdentity

STORE_VARIABLE = "DSP_WORKER_SERVER_STORE"
PID_HEADER = "x-worker-pid"
ONE = publication("one")
_LOG_FORMAT = "%(levelname)s %(name)s %(message)s"


def agreement_store(path: str) -> SqlStore:
    """Open, creating it on first use, the agreement store at ``path``."""
    return SqlStore(Backend.sqlite(path), entry_records={DspAgreementEntry: DspAgreementRecord})


class Authenticator:
    """``Party <name>`` authenticates a party that never expires; any other value is an anonymous-session token."""

    def __init__(self, sessions: AnonymousSessions) -> None:
        self._sessions = sessions

    @property
    def auth(self) -> dict[str, str]:
        return self._sessions.auth

    def authenticate(self, authorization: str) -> Party | SessionIdentity | None:
        scheme, _, name = authorization.partition(" ")
        if scheme == "Party" and name.isalnum():
            return Party(party(name))
        return self._sessions.authenticate(authorization)

    def challenge(self, authorizations: Sequence[str]) -> SessionChallenge:
        return self._sessions.challenge(authorizations)


def _post(url: str, document: dict[str, JsonValue]) -> int:
    """POST ``document`` over plain HTTP to the host, port and path of ``url``; blocking."""
    target = urlsplit(url)
    connection = http.client.HTTPConnection(target.hostname or "", target.port, timeout=30)
    try:
        headers = {"content-type": "application/json", PID_HEADER: str(os.getpid())}
        connection.request("POST", target.path, json.dumps(document), headers)
        return connection.getresponse().status
    finally:
        connection.close()


async def send(url: str, document: dict[str, JsonValue]) -> int:
    """Deliver one callback from this worker, answering the receiver's status."""
    return await asyncio.to_thread(_post, url, document)


def _reporting_pid(app: ASGIApp) -> ASGIApp:
    """Wrap ``app`` so that every HTTP response names this worker's pid."""
    pid = (PID_HEADER.encode(), str(os.getpid()).encode())

    async def reporting(scope: Scope, receive: Receive, send: Send) -> None:
        async def sending(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", ()), pid]}
            await send(message)

        await app(scope, receive, sending if scope["type"] == "http" else send)

    return reporting


def create_app() -> ASGIApp:
    """Build one worker's application: an automatically progressing provider with an agreement store."""
    logging.basicConfig(format=_LOG_FORMAT)
    sessions = AnonymousSessions(
        key=MultiprocessMemoryStateHandler.from_environment().shared_secret("anonymous-sessions")
    )
    provider = DspProvider(
        config(dsp_mount="/dsp"),
        publications=(DspPublicationRecord(dataset=ONE),),
        authenticator=Authenticator(sessions),
        callback_sender=send,
        expiry_sweep_interval=timedelta(seconds=0.5),
        shutdown_drain=timedelta(seconds=10),
        agreement_store=agreement_store(os.environ[STORE_VARIABLE]),
        allow_private_callback_addresses=True,
        limits={"pending_callback_wait_seconds": 10},  # a loaded test machine may be slow to answer a callback
    )
    dsp = create_dsp_app(provider, endpoints={"session": create_anonymous_session_app(sessions)})
    return _reporting_pid(compose_asgi_apps([ASGIAppMount("/dsp", dsp)]))


def _stop_at_end_of_input() -> None:
    """Send this process ``SIGTERM`` once its standard input reaches end of file."""
    while os.read(0, 4096):  # unbuffered: a daemon thread in a buffered read aborts the interpreter's exit
        pass
    os.kill(os.getpid(), signal.SIGTERM)


def main(store: str, max_requests: str | None = None) -> None:
    """Create the agreement store, then serve three workers inside a state manager."""
    logging.basicConfig(format=_LOG_FORMAT)
    threading.Thread(target=_stop_at_end_of_input, daemon=True).start()
    agreement_store(store)  # created in the parent, before any worker opens it
    os.environ[STORE_VARIABLE] = store
    with DspStateManager() as manager:
        assert manager._process is not None  # the manager's pid has no public accessor; this is test code
        print(f"manager {manager.directory} {manager._process.pid}", flush=True)
        uvicorn.run(
            "dsp_worker_support:create_app",
            factory=True,
            workers=3,
            host="127.0.0.1",
            port=0,
            limit_max_requests=int(max_requests) if max_requests else None,
        )


if __name__ == "__main__":
    main(*sys.argv[1:])
