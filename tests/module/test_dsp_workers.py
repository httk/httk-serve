"""A DSP provider served by real uvicorn worker processes sharing one ``DspStateManager``.

Each test runs ``dsp_worker_support`` (three workers, an agreement store on a
SQLite file) in a session of its own, sends every request on a fresh connection
so that requests spread over the workers, and receives the consumer callbacks
on a local HTTP server. Responses and callbacks name the worker that made them.
"""

import asyncio
import http.client
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from glob import glob
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import TESTS_DIR
from dsp_worker_support import ONE, PID_HEADER, agreement_store
from test_dsp_identity import OFFER, _message

from httk.serve.dsp import MultiprocessMemoryStateHandler
from httk.serve.dsp.agreements import _agreement_rows
from httk.serve.dsp.models import NegotiationRecord, TransferRecord
from httk.serve.dsp.multiprocess import DSP_STATE_MANAGER_VARIABLE

AGREEMENT = "ContractAgreementMessage"
FINALIZED = "ContractNegotiationEventMessage"
TERMINATION = "ContractNegotiationTerminationMessage"
START = "TransferStartMessage"
ALICE = "Party alice"
BOB = "Party bob"

type Document = dict[str, Any]


def _until[T](probe: Callable[[], T | None], timeout: float = 30) -> T:
    """Poll ``probe`` until it returns a true value, for at most ``timeout`` seconds, and return that value."""
    deadline = time.monotonic() + timeout
    while not (value := probe()):
        assert time.monotonic() < deadline, "the expected state was never reached"
        time.sleep(0.05)
    return value


def _is(type_name: str, provider_pid: str) -> Callable[[Document], bool]:
    return lambda document: document.get("@type") == type_name and document.get("providerPid") == provider_pid


class Receiver(ThreadingHTTPServer):
    """Consumer callback endpoint recording each callback with the pid of the worker that sent it.

    A callback that ``hold`` selects waits until :meth:`close`, and one that
    ``slow`` selects is answered after 0.5 s; one that ``refuse`` selects is
    answered ``500``, every other ``200``. A callback whose ``@type`` and
    ``consumerPid`` key one of the ``reactions`` first starts that reaction,
    the consumer's next message, on a thread of its own, and is answered 0.2 s
    later: the message reaches the provider while the callback is in flight, as
    that of a consumer sending it while it acknowledges the callback.
    """

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Callback)
        self.calls: list[tuple[Document, int]] = []
        self.changed = threading.Condition()
        self.hold: Callable[[Document], bool] = lambda _document: False
        self.refuse: Callable[[Document], bool] = lambda _document: False
        self.slow: Callable[[Document], bool] = lambda _document: False
        self.reactions: dict[tuple[str, str], Callable[[Document], None]] = {}
        self.released = threading.Event()
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def callback(self) -> str:
        """The consumer's callback address; the workers' sender posts to it over plain HTTP."""
        return f"https://127.0.0.1:{self.server_address[1]}/callback"

    def handle_error(self, request: object, client_address: object) -> None:
        """Ignore a connection that a killed worker left."""

    def wait(self, predicate: Callable[[Document], bool]) -> tuple[Document, int]:
        """Wait for the first callback ``predicate`` selects; return it and the pid of its sender."""

        def found() -> tuple[Document, int] | None:
            return next((call for call in self.calls if predicate(call[0])), None)

        with self.changed:
            call = self.changed.wait_for(found, 30)
        assert call is not None, f"no such callback among {[document['@type'] for document, _pid in self.calls]}"
        return call

    def close(self) -> None:
        self.released.set()
        self.shutdown()
        self.server_close()


class _Callback(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        receiver = cast(Receiver, self.server)
        document = json.loads(self.rfile.read(int(self.headers["content-length"])))
        with receiver.changed:
            receiver.calls.append((document, int(self.headers[PID_HEADER])))
            receiver.changed.notify_all()
        reaction = receiver.reactions.pop((document.get("@type"), document.get("consumerPid")), None)
        if reaction is not None:
            threading.Thread(target=reaction, args=(document,), daemon=True).start()
            time.sleep(0.2)  # the callback is still in flight, not a synchronization
        if receiver.hold(document):
            receiver.released.wait(60)
        elif receiver.slow(document):
            time.sleep(0.5)  # the callback is still in flight, not a synchronization
        self.send_response(500 if receiver.refuse(document) else 200)
        self.send_header("content-length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


class Server:
    """``python -m dsp_worker_support`` in a session of its own, logging to a file in ``directory``.

    The server stops at the end of its standard input, so that it never outlives this process.
    """

    def __init__(self, directory: Path, store: Path, max_requests: int | None = None) -> None:
        self.log_path = directory / f"server-{len(list(directory.glob('server-*.log')))}.log"
        self.manager_directory: str | None = None
        self.served: list[int] = []
        self._status: int | None = None
        paths = [str(TESTS_DIR), str(TESTS_DIR / "module"), *os.environ.get("PYTHONPATH", "").split(os.pathsep)]
        environment = {**os.environ, "PYTHONPATH": os.pathsep.join(path for path in paths if path)}
        environment.pop(DSP_STATE_MANAGER_VARIABLE, None)
        arguments = [str(store)] if max_requests is None else [str(store), str(max_requests)]
        with self.log_path.open("wb") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "dsp_worker_support", *arguments],
                stdin=subprocess.PIPE,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=environment,
                cwd=directory,
                start_new_session=True,
            )
        try:
            self.manager_directory, manager_pid = _until(lambda: self._logged(r"^manager (\S+) (\d+)$"), 60)
            self.manager_pid = int(manager_pid)
            self.port = int(_until(lambda: self._logged(r"Uvicorn running on http://127\.0\.0\.1:(\d+)"), 60)[0])
            _until(lambda: self._logged(r"((?:Application startup complete\.[\s\S]*){3})"), 60)
        except BaseException:
            self.stop()
            print(self.tail())
            raise

    def log(self) -> str:
        """Return what the server has logged so far."""
        return self.log_path.read_text(errors="replace")

    def tail(self) -> str:
        """Return the end of the log, for a failure's report."""
        return f"server log, last lines:\n{''.join(self.log().splitlines(keepends=True)[-60:])}"

    def _logged(self, pattern: str) -> tuple[str, ...] | None:
        """Return the groups of ``pattern`` in the log once it is there; fail at once if the server exited."""
        assert self.process.poll() is None, "the server exited"
        match = re.search(pattern, self.log(), re.MULTILINE)
        return None if match is None else match.groups()

    def call(
        self, method: str, path: str, document: Document | None = None, authorization: str | None = ALICE
    ) -> tuple[int, int, Any]:
        """Send one request on a new connection; return its status, the pid of the worker serving it and its body.

        A worker that stops closes the connections it accepted without reading a request: a ``GET`` is sent again once.
        """
        headers = {"content-type": "application/json", "connection": "close"}
        if authorization is not None:
            headers["authorization"] = authorization
        try:
            response, body = self._send(method, path, document, headers)
        except (ConnectionResetError, http.client.RemoteDisconnected):
            if method != "GET":
                raise
            response, body = self._send(method, path, document, headers)
        worker = int(response.getheader(PID_HEADER) or 0)
        self.served.append(worker)
        return response.status, worker, json.loads(body) if body else None

    def _send(
        self, method: str, path: str, document: Document | None, headers: dict[str, str]
    ) -> tuple[http.client.HTTPResponse, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            connection.request(method, path, None if document is None else json.dumps(document), headers)
            response = connection.getresponse()
            return response, response.read()
        finally:
            connection.close()

    def state(self, kind: str, provider_pid: str, authorization: str = ALICE) -> str | None:
        """Return the state of a process as any worker reports it, or ``None`` if it is not found."""
        status, _worker, body = self.call("GET", f"/dsp/2025-1/{kind}/{provider_pid}", authorization=authorization)
        return body["state"] if status == 200 else None

    def workers(self) -> set[int]:
        """Return the live uvicorn worker processes of the server, read from Linux ``/proc``."""
        found = set()
        for children in glob(f"/proc/{self.process.pid}/task/*/children"):
            with suppress(OSError), open(children) as file:
                for pid in file.read().split():
                    with (
                        suppress(OSError),
                        open(f"/proc/{pid}/stat") as stat,
                        open(f"/proc/{pid}/cmdline", "rb") as cmd,
                    ):
                        if stat.read().rpartition(")")[2].split()[0] != "Z" and b"spawn_main" in cmd.read():
                            found.add(int(pid))
        return found

    def stop(self) -> int:
        """Stop the server as a service manager would, kill whatever is left of its session, and return its status."""
        if self._status is not None:
            return self._status
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            with suppress(subprocess.TimeoutExpired):
                self.process.wait(30)
        with suppress(ProcessLookupError):
            os.killpg(self.process.pid, signal.SIGKILL)
        self._status = self.process.wait()
        assert self.process.stdin is not None
        self.process.stdin.close()
        if self.manager_directory is not None:
            shutil.rmtree(self.manager_directory, ignore_errors=True)  # only left behind by a killed manager
        return self._status


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    receiver = Receiver()
    try:
        yield receiver
    finally:
        receiver.close()


@contextmanager
def _serving(tmp_path: Path, receiver: Receiver, max_requests: int | None = None) -> Iterator[Server]:
    """Run a server over the agreement store ``tmp_path/agreements.sqlite``, releasing held callbacks before it stops.

    A failure inside the block prints the end of the server's log.
    """
    server = Server(tmp_path, tmp_path / "agreements.sqlite", max_requests)
    try:
        yield server
    except BaseException:
        print(server.tail())
        raise
    finally:
        receiver.released.set()
        server.stop()


def _after(
    receiver: Receiver, type_name: str, consumer_pid: str, send: Callable[[str], tuple[int, int, Any]]
) -> queue.Queue[tuple[int, int, Any] | BaseException]:
    """Have the receiver call ``send`` with the ``providerPid`` of the first ``type_name`` callback to ``consumer_pid``.

    It is called while that callback is in flight; its answer, or what it raised, is put in the queue returned.
    """
    answers: queue.Queue[tuple[int, int, Any] | BaseException] = queue.Queue()

    def react(document: Document) -> None:
        try:
            answers.put(send(str(document["providerPid"])))
        except BaseException as error:  # handed to the test thread
            answers.put(error)

    receiver.reactions[(type_name, consumer_pid)] = react
    return answers


def _answer(answers: queue.Queue[tuple[int, int, Any] | BaseException]) -> tuple[int, int, Any]:
    """Return the answer :func:`_after` put in ``answers``, raising what its request raised."""
    answer = answers.get(timeout=30)
    if isinstance(answer, BaseException):
        raise answer
    return answer


def _negotiate(
    server: Server, receiver: Receiver, consumer_pid: str, authorization: str = ALICE
) -> tuple[str, str, int]:
    """Request a negotiation of dataset ``one`` and verify its agreement while it is being acknowledged.

    The verification, sent before the worker that sent the agreement has committed it, waits for that.

    :return: The ``providerPid``, the agreement id, and the pid of the worker that created the negotiation.
    """

    def verify(provider_pid: str) -> tuple[int, int, Any]:
        verification = _message(
            "ContractAgreementVerificationMessage", providerPid=provider_pid, consumerPid=consumer_pid
        )
        path = f"/dsp/2025-1/negotiations/{provider_pid}/agreement/verification"
        return server.call("POST", path, verification, authorization)

    verified = _after(receiver, AGREEMENT, consumer_pid, verify)
    request = _message(
        "ContractRequestMessage", consumerPid=consumer_pid, callbackAddress=receiver.callback, offer=OFFER
    )
    status, creator, body = server.call("POST", "/dsp/2025-1/negotiations/request", request, authorization)
    assert status == 201, body
    provider_pid = str(body["providerPid"])
    agreement, _sender = receiver.wait(_is(AGREEMENT, provider_pid))
    status, _worker, body = _answer(verified)
    assert status == 200, body
    return provider_pid, str(agreement["agreement"]["@id"]), creator


def _request_transfer(
    server: Server, receiver: Receiver, agreement: str, consumer_pid: str, authorization: str = ALICE
) -> tuple[int, int, Any]:
    """Request a transfer under ``agreement``; return the status of the answer, its worker's pid and its body."""
    request = _message(
        "TransferRequestMessage",
        consumerPid=consumer_pid,
        callbackAddress=receiver.callback,
        agreementId=agreement,
        format=ONE.file_format,
    )
    return server.call("POST", "/dsp/2025-1/transfers/request", request, authorization)


def _transfer(
    server: Server, receiver: Receiver, agreement: str, consumer_pid: str, authorization: str = ALICE
) -> tuple[str, int]:
    """Request a transfer under ``agreement`` and wait until it is started.

    :return: Its ``providerPid`` and the pid of the worker that created it.
    """
    status, creator, body = _request_transfer(server, receiver, agreement, consumer_pid, authorization)
    assert status == 201, body
    provider_pid = str(body["providerPid"])
    receiver.wait(_is(START, provider_pid))
    _until(lambda: server.state("transfers", provider_pid, authorization) == "STARTED")
    return provider_pid, creator


def _answered_elsewhere(server: Server, path: str, state: str, authorization: str, excluded: set[int]) -> None:
    """Poll ``path`` until a worker not in ``excluded`` answers it in ``state``; every answer must be ``200``."""

    def elsewhere() -> bool:
        status, worker, body = server.call("GET", path, authorization=authorization)
        assert status == 200, (worker, body)
        return worker not in excluded and body["state"] == state

    _until(elsewhere)


def _void(store: Path, agreement: str) -> set[bool]:
    """Return the ``void`` values of the stored rows of ``agreement``."""
    return {row.void for row in _agreement_rows(agreement_store(str(store)), agreement)}


def _records(server: Server, negotiations: list[str], transfers: list[str]) -> list[NegotiationRecord | TransferRecord]:
    """Read processes from the server's state manager through a handler of the test's own."""

    async def read() -> list[NegotiationRecord | TransferRecord]:
        handler = MultiprocessMemoryStateHandler(server.manager_directory, on_lost=lambda: None)
        await handler.open()
        try:
            found: list[NegotiationRecord | TransferRecord] = [await handler.negotiation(pid) for pid in negotiations]
            return found + [await handler.transfer(pid) for pid in transfers]
        finally:
            await handler.close()

    return asyncio.run(read())


def _errors(log: str) -> list[str]:
    return [line for line in log.splitlines() if line.startswith(("ERROR", "CRITICAL", "Traceback"))]


def test_one_flow_served_by_several_workers_shares_its_state_and_session(tmp_path: Path, receiver: Receiver) -> None:
    with _serving(tmp_path, receiver) as server:
        status, issuer, body = server.call("POST", "/dsp/session", authorization=None)
        assert status == 200, body
        token = f"Bearer {body['access_token']}"
        negotiation, agreement, creator = _negotiate(server, receiver, "n1", token)
        receiver.wait(_is(FINALIZED, negotiation))
        # A worker that neither created the negotiation nor issued the session answers it, finalized, for the token.
        _answered_elsewhere(server, f"/dsp/2025-1/negotiations/{negotiation}", "FINALIZED", token, {creator, issuer})
        transfer, creator = _transfer(server, receiver, agreement, "t1", token)
        _answered_elsewhere(server, f"/dsp/2025-1/transfers/{transfer}", "STARTED", token, {creator})

        def complete(provider_pid: str) -> tuple[int, int, Any]:
            completion = _message("TransferCompletionMessage", providerPid=provider_pid, consumerPid="t2")
            return server.call("POST", f"/dsp/2025-1/transfers/{provider_pid}/completion", completion, token)

        # A completion sent while the start is being acknowledged waits for the start to be committed.
        completed = _after(receiver, START, "t2", complete)
        status, _creator, body = _request_transfer(server, receiver, agreement, "t2", token)
        assert status == 201, body
        status, _worker, answer = _answer(completed)
        assert status == 200, answer
        assert server.state("transfers", body["providerPid"], token) == "COMPLETED"
        assert _errors(server.log()) == []


@pytest.mark.extended
def test_a_worker_killed_while_it_announces_a_finalization_is_recovered_by_a_survivor(
    tmp_path: Path, receiver: Receiver
) -> None:
    if not glob("/proc/self/task/*/children"):
        pytest.skip("the worker processes are read from Linux /proc/<pid>/task/<tid>/children")
    store = tmp_path / "agreements.sqlite"
    receiver.hold = lambda document: document.get("@type") == FINALIZED
    with _serving(tmp_path, receiver) as server:
        negotiation, agreement, _creator = _negotiate(server, receiver, "n1")
        _finalization, sender = receiver.wait(_is(FINALIZED, negotiation))
        workers = server.workers()
        assert sender in workers and len(workers) == 3
        assert _void(store, agreement) == {False}  # stored before it is announced
        os.kill(sender, signal.SIGKILL)
        # Its delivery's outcome is unknown: a survivor's recovery terminates the negotiation and voids the agreement.
        termination, survivor = receiver.wait(_is(TERMINATION, negotiation))
        assert survivor != sender and termination["code"] == "callback-failed"
        _until(lambda: server.state("negotiations", negotiation) == "TERMINATED")
        _until(lambda: _void(store, agreement) == {False, True})
        status, _worker, body = _request_transfer(server, receiver, agreement, "t1")
        assert (status, body["code"]) == (400, "invalid-agreement")
        # uvicorn replaces the killed worker.
        _until(lambda: len(server.workers() - workers) == 1 and len(server.workers()) == 3)
        assert _errors(server.log()) == []


@pytest.mark.extended
def test_workers_recycled_with_callbacks_in_flight_drain_them_and_complete_every_flow(
    tmp_path: Path, receiver: Receiver
) -> None:
    # Each worker stops after one request, while the callback that request scheduled is still being answered.
    # A worker may serve the requests that arrive within one tick of its main loop (0.1 s), and those it already
    # accepted, before it stops, so the three first workers can absorb several rounds. Rounds continue until a fourth
    # recycle, that of a replacement worker, is logged: the flows then span worker generations.
    receiver.slow = lambda document: document.get("@type") in {AGREEMENT, FINALIZED}
    with _serving(tmp_path, receiver, max_requests=1) as server:
        negotiations, transfers = [], []
        number = 0
        while number < 3 or server.log().count("Maximum request limit of 1 exceeded") < 4:
            assert number < 10, "workers were not recycled four times in ten rounds"
            negotiation, agreement, _creator = _negotiate(server, receiver, f"n{number}")
            receiver.wait(_is(FINALIZED, negotiation))  # a transfer may be requested before it is committed
            status, _worker, body = _request_transfer(server, receiver, agreement, f"t{number}")
            assert status == 201, body
            receiver.wait(_is(START, body["providerPid"]))
            negotiations.append(negotiation)
            transfers.append(body["providerPid"])
            number += 1

        def settled() -> list[NegotiationRecord | TransferRecord] | None:
            """The records once every callback is committed; read from the manager, which recycles no worker."""
            records = _records(server, negotiations, transfers)
            return records if all(record.pending_transition is None for record in records) else None

        records = _until(settled)
        assert [record.state for record in records] == ["FINALIZED"] * number + ["STARTED"] * number
        assert all(record.claim is None for record in records)
        assert not any(record.delivery.out_of_sync for record in records)
        assert [document["@type"] for document, _pid in receiver.calls if document["@type"] == TERMINATION] == []
        assert _errors(server.log()) == []
        assert server.stop() == 0
    assert _errors(server.log()) == []


@pytest.mark.extended
def test_the_loss_of_the_state_manager_stops_the_whole_server(tmp_path: Path, receiver: Receiver) -> None:
    with _serving(tmp_path, receiver) as server:
        assert server.manager_directory is not None and os.path.isdir(server.manager_directory)
        os.kill(server.manager_pid, signal.SIGKILL)
        assert server.process.wait(30) == 0  # a stop, as for SIGTERM: a service manager must restart it on any exit
        assert not os.path.exists(server.manager_directory)
        log = server.log()
        assert "CRITICAL httk.serve.dsp.multiprocess the DSP state manager exited unexpectedly" in log
        # The parent stopped itself with SIGTERM, rather than stopping once its respawned workers failed to start.
        assert "Received SIGTERM, exiting." in log and "failed to start" not in log
        # The parent reaped its workers and the manager before it exited; multiprocessing's resource tracker,
        # which uvicorn's spawn context starts, may outlive it briefly. Then nothing of its session is left.

        def gone() -> bool:
            try:
                os.killpg(server.process.pid, 0)
            except ProcessLookupError:
                return True
            return False

        _until(gone)


@pytest.mark.extended
def test_a_restarted_server_honours_the_stored_agreement_and_refuses_the_voided_one(
    tmp_path: Path, receiver: Receiver
) -> None:
    store = tmp_path / "agreements.sqlite"
    with _serving(tmp_path, receiver) as server:
        kept, kept_agreement, _creator = _negotiate(server, receiver, "n1")
        _until(lambda: server.state("negotiations", kept) == "FINALIZED")
        # A refused finalization terminates its negotiation, and voids the agreement stored before it was sent.
        receiver.refuse = lambda document: document.get("@type") == FINALIZED
        voided, voided_agreement, _creator = _negotiate(server, receiver, "n2", BOB)
        receiver.wait(_is(TERMINATION, voided))
        _until(lambda: _void(store, voided_agreement) == {False, True})
        assert _void(store, kept_agreement) == {False}
        assert server.stop() == 0
    receiver.refuse = lambda _document: False
    with _serving(tmp_path, receiver) as server:
        status, _worker, _body = server.call("GET", f"/dsp/2025-1/negotiations/{kept}")
        assert status == 404  # the state is lost, the agreement is not
        _transfer(server, receiver, kept_agreement, "t1")
        status, _worker, body = _request_transfer(server, receiver, voided_agreement, "t2", BOB)
        assert (status, body["code"]) == (400, "invalid-agreement")
        assert _errors(server.log()) == []
