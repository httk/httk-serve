"""The DSP state manager process and the multiprocess handler connecting worker processes to it."""

import asyncio
import copy
import gc
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import suppress
from dataclasses import replace
from multiprocessing.managers import RemoteError
from types import MappingProxyType
from typing import Any

import anyio
import pytest
from test_dsp_state import NO_LIMITS, NOW, SERVICE, negotiation, transfer

from httk.serve.dsp import multiprocess
from httk.serve.dsp.models import AgreementRecord, DeliveryStatus, freeze_json
from httk.serve.dsp.multiprocess import (
    DSP_STATE_MANAGER_VARIABLE,
    DspStateManager,
    MultiprocessMemoryStateHandler,
    _ConnectionLost,
)
from httk.serve.dsp.state import (
    DspStateHandler,
    ProcessLimitReached,
    SingleProcessMemoryStateHandler,
    TransitionRejected,
)

_SERVER = [sys.executable, "-P", "-m", "httk.serve.dsp._state_server"]


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> Iterator[DspStateManager]:
    """Run a state manager for the test, with no shared-secret error recorded before it."""
    monkeypatch.setattr(multiprocess, "_secret_errors", [])
    with DspStateManager() as manager:
        yield manager


def _directory(manager: DspStateManager) -> str:
    assert manager.directory is not None
    return manager.directory


def _server_pid(manager: DspStateManager) -> int:
    process = manager._process
    assert process is not None
    return process.pid


def _opened(manager: DspStateManager, on_lost: Callable[[], None] | None = None) -> MultiprocessMemoryStateHandler:
    handler = MultiprocessMemoryStateHandler(_directory(manager), on_lost=on_lost)
    asyncio.run(handler.open())
    return handler


def _stop(pid: int) -> None:
    """Stop process ``pid`` with ``SIGSTOP`` and wait until every thread of it has stopped (read from Linux ``/proc``)."""
    if not os.path.isdir("/proc/self/task"):
        pytest.skip("waiting for a stopped process reads Linux /proc")
    os.kill(pid, signal.SIGSTOP)
    tasks = f"/proc/{pid}/task"
    deadline = time.monotonic() + 10
    while True:
        assert time.monotonic() < deadline, "the process did not stop"
        states = []
        for task in os.listdir(tasks):
            with suppress(FileNotFoundError), open(f"{tasks}/{task}/stat") as file:  # a thread may end meanwhile
                states.append(file.read().rpartition(")")[2].split()[0])
        if all(state == "T" for state in states):
            return
        time.sleep(0.001)


def _mode(path: str) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_the_manager_serves_from_a_private_directory_it_exports_and_removes(manager: DspStateManager) -> None:
    directory = _directory(manager)
    assert os.environ[DSP_STATE_MANAGER_VARIABLE] == directory
    assert sorted(os.listdir(directory)) == ["anonymous-sessions", "authkey", "socket"]
    assert _mode(directory) == 0o700
    for name in ("anonymous-sessions", "authkey"):
        assert _mode(os.path.join(directory, name)) == 0o600
        with open(os.path.join(directory, name), "rb") as file:
            assert len(file.read()) == 32
    assert stat.S_ISSOCK(os.stat(os.path.join(directory, "socket")).st_mode)
    with pytest.raises(RuntimeError, match="already runs"):
        manager.start()
    with pytest.raises(RuntimeError, match="already set"):
        DspStateManager().start()
    process = manager._process
    assert process is not None
    manager.shutdown()
    assert process.returncode == 0  # it exited at the end of its input
    assert not os.path.exists(directory) and DSP_STATE_MANAGER_VARIABLE not in os.environ
    assert manager.directory is None
    manager.shutdown()  # again: nothing happens


def test_the_server_ignores_termination_signals_and_exits_removing_its_directory_at_end_of_input() -> None:
    directory = tempfile.mkdtemp()
    with open(os.path.join(directory, "authkey"), "wb") as file:
        file.write(b"k" * 32)
    server = subprocess.Popen([*_SERVER, directory], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert server.stdin is not None and server.stdout is not None
    try:
        assert server.stdout.readline() == b"ready\n"
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            server.send_signal(number)
        with pytest.raises(subprocess.TimeoutExpired):
            server.wait(0.3)
        assert server.stdout.read() == b""  # standard output was redirected after ``ready``
        server.stdin.close()
        assert server.wait(10) == 0
        assert not os.path.exists(directory)
    finally:
        if server.poll() is None:
            server.kill()
            server.wait()


def test_a_server_that_cannot_listen_says_why() -> None:
    directory = tempfile.mkdtemp()
    try:
        with open(os.path.join(directory, "authkey"), "wb") as file:
            file.write(b"k" * 32)
        os.mkdir(os.path.join(directory, "socket"))
        server = subprocess.run([*_SERVER, directory], input=b"", capture_output=True, timeout=30, check=False)
        assert server.returncode == 1
        assert server.stdout.startswith(b"cannot listen at ")
    finally:
        os.rmdir(os.path.join(directory, "socket"))
        os.remove(os.path.join(directory, "authkey"))
        os.rmdir(directory)


def test_a_socket_path_beyond_the_unix_limit_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: os.PathLike[str]
) -> None:
    deep = os.path.join(tmp_path, "d" * 100)
    os.mkdir(deep)
    monkeypatch.setattr(tempfile, "tempdir", deep)
    with pytest.raises(RuntimeError, match="exceeds the 10[37]-byte limit"):
        DspStateManager().start()
    assert os.listdir(deep) == [] and DSP_STATE_MANAGER_VARIABLE not in os.environ
    # Without the check the server itself fails to listen, and says why.
    monkeypatch.setattr(multiprocess, "_SOCKET_PATH_MAX", 1000)
    with pytest.raises(RuntimeError, match="failed to start: cannot listen at .*too long"):
        DspStateManager().start()
    assert os.listdir(deep) == [] and DSP_STATE_MANAGER_VARIABLE not in os.environ


def test_a_server_not_exiting_at_shutdown_is_killed(manager: DspStateManager, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(multiprocess, "_EXIT_SECONDS", 0.2)
    process, directory = manager._process, _directory(manager)
    assert process is not None
    _stop(process.pid)
    manager.shutdown()
    assert process.returncode == -signal.SIGKILL
    assert not os.path.exists(directory) and DSP_STATE_MANAGER_VARIABLE not in os.environ


_LOSES_ITS_SERVER = """
import os, signal, sys, time
from httk.serve.dsp.multiprocess import DspStateManager

signal.signal(signal.SIGTERM, lambda *_: os._exit(3))  # like uvicorn with one worker: the block is never left
with DspStateManager() as manager:
    print(manager.directory, flush=True)
    os.kill(manager._process.pid, signal.SIGKILL)
    time.sleep(30)
"""


def test_a_manager_whose_server_dies_stops_its_process_with_sigterm() -> None:
    parent = subprocess.run(
        [sys.executable, "-c", _LOSES_ITS_SERVER], capture_output=True, text=True, timeout=60, check=False
    )
    assert parent.returncode == 3, parent.stderr
    assert "the DSP state manager exited unexpectedly" in parent.stderr
    directory = parent.stdout.strip()
    assert directory and not os.path.exists(directory)


def test_shared_secrets_are_read_from_the_manager_and_never_raise(
    manager: DspStateManager, monkeypatch: pytest.MonkeyPatch, tmp_path: os.PathLike[str]
) -> None:
    with open(os.path.join(_directory(manager), "anonymous-sessions"), "rb") as file:
        secret = file.read()
    assert MultiprocessMemoryStateHandler.from_environment().shared_secret("anonymous-sessions") == secret
    assert MultiprocessMemoryStateHandler(_directory(manager)).shared_secret("anonymous-sessions") == secret
    MultiprocessMemoryStateHandler().raise_recorded_error()  # nothing recorded
    short = os.path.join(tmp_path, "anonymous-sessions")
    with open(short, "wb") as file:
        file.write(b"s" * 31)
    failing = {
        "unknown": (MultiprocessMemoryStateHandler(_directory(manager)), "authkey"),
        "shorter than 32 bytes": (MultiprocessMemoryStateHandler(str(tmp_path)), "anonymous-sessions"),
        "No such file": (MultiprocessMemoryStateHandler(os.path.join(tmp_path, "gone")), "anonymous-sessions"),
    }
    for reason, (handler, name) in failing.items():
        monkeypatch.setattr(multiprocess, "_secret_errors", [])
        key = handler.shared_secret(name)
        assert len(key) == 32 and key not in (secret, b"s" * 31)
        with pytest.raises(RuntimeError, match=reason):
            MultiprocessMemoryStateHandler().raise_recorded_error()  # any handler reports it
    monkeypatch.setattr(multiprocess, "_secret_errors", [])
    with monkeypatch.context() as environment:
        environment.delenv(DSP_STATE_MANAGER_VARIABLE)
        handler = MultiprocessMemoryStateHandler.from_environment()
        assert len(handler.shared_secret("anonymous-sessions")) == 32
    with pytest.raises(RuntimeError, match=f"{DSP_STATE_MANAGER_VARIABLE} is not set"):
        handler.raise_recorded_error()


def test_a_handler_is_used_only_once_opened_and_opening_needs_a_reachable_manager(
    monkeypatch: pytest.MonkeyPatch, tmp_path: os.PathLike[str]
) -> None:
    monkeypatch.delenv(DSP_STATE_MANAGER_VARIABLE, raising=False)
    handler = MultiprocessMemoryStateHandler.from_environment()
    with pytest.raises(RuntimeError, match="the DSP application.s lifespan opens it"):
        asyncio.run(handler.negotiation("provider"))
    with pytest.raises(RuntimeError, match="DspStateManager"):
        asyncio.run(handler.open())
    with open(os.path.join(tmp_path, "authkey"), "wb") as file:
        file.write(b"k" * 32)
    with pytest.raises(RuntimeError, match="cannot reach the DspStateManager"):
        asyncio.run(MultiprocessMemoryStateHandler(str(tmp_path)).open())
    asyncio.run(handler.close())  # closing an unopened handler does nothing


@pytest.mark.parametrize("loss", ["shutdown", "killed-with-calls-in-flight"])
def test_a_lost_connection_is_reported_once_and_refuses_every_later_call(manager: DspStateManager, loss: str) -> None:
    lost: list[bool] = []
    handler = _opened(manager, on_lost=lambda: lost.append(True))
    asyncio.run(handler.register("w", os.getpid(), provider=SERVICE))

    async def in_flight() -> None:
        server = _server_pid(manager)
        _stop(server)
        calls = [asyncio.ensure_future(handler.negotiation("provider")) for _call in range(3)]
        await asyncio.sleep(0.05)  # the first is sent, the others queue behind it
        manager._disarmed.set()  # this process is not to be stopped for it
        os.kill(server, signal.SIGKILL)
        for call in calls:
            with pytest.raises(_ConnectionLost, match="DSP state manager connection lost"):
                await call

    if loss == "shutdown":
        manager.shutdown()
    else:
        asyncio.run(in_flight())
    for _call in range(2):
        with pytest.raises(_ConnectionLost, match="DSP state manager connection lost"):
            asyncio.run(handler.negotiation("provider"))
    with pytest.raises(_ConnectionLost, match="connection lost"):
        asyncio.run(handler.register("w", os.getpid(), provider=SERVICE))
    assert lost == [True]  # reported once: what it raises is the typed loss, which the sweep logs briefly


def test_a_cancelled_call_completes_before_the_cancellation_is_raised(
    manager: DspStateManager, caplog: pytest.LogCaptureFixture
) -> None:
    """Cancelled at every await, as anyio does, a started call still takes effect before it raises."""
    handler = _opened(manager)
    server = _server_pid(manager)

    async def cancelled(call: Awaitable[object]) -> asyncio.Task[object]:
        task = asyncio.ensure_future(call)
        await asyncio.sleep(0)  # the task runs to its first suspension: the call is sent, and held there
        for _attempt in range(3):
            task.cancel()
            await asyncio.sleep(0.05)
            assert not task.done()
        os.kill(server, signal.SIGCONT)
        with pytest.raises(asyncio.CancelledError):
            await task
        return task

    async def exercise() -> None:
        _stop(server)
        await cancelled(handler.create_negotiation(negotiation(), **NO_LIMITS))
        assert (await handler.negotiation("provider")).state == "REQUESTED"  # it happened
        _stop(server)
        await cancelled(handler.negotiation("missing"))  # its KeyError gives way to the cancellation

    try:
        asyncio.run(exercise())
    finally:
        os.kill(server, signal.SIGCONT)
    gc.collect()
    assert "never retrieved" not in caplog.text  # the KeyError given way to the cancellation is not logged


def test_a_call_cancelled_by_an_anyio_scope_completes_without_spinning(
    manager: DspStateManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An anyio cancel scope, as Starlette's on a disconnect, waits for a started call idle, then cancels."""
    handler = _opened(manager)
    server = _server_pid(manager)
    wait = asyncio.wait
    waits = 0

    async def counted(*args: Any, **kwargs: Any) -> Any:
        nonlocal waits
        waits += 1
        return await wait(*args, **kwargs)

    async def exercise() -> tuple[bool, float]:
        _stop(server)
        resume = threading.Timer(0.3, os.kill, (server, signal.SIGCONT))
        start = time.monotonic()
        resume.start()
        try:
            with monkeypatch.context() as patch, anyio.move_on_after(0.02) as scope:
                patch.setattr(multiprocess.asyncio, "wait", counted)
                await handler.create_negotiation(negotiation(), **NO_LIMITS)
                pytest.fail("the cancellation was not raised once the call completed")
        finally:
            resume.cancel()
            resume.join()
        elapsed = time.monotonic() - start
        assert (await handler.negotiation("provider")).state == "REQUESTED"  # it happened
        return scope.cancel_called, elapsed

    try:
        cancelled, elapsed = asyncio.run(exercise())
    finally:
        os.kill(server, signal.SIGCONT)
    assert cancelled
    assert elapsed >= 0.25  # it waited for the call
    assert waits == 1, f"the wait spun: it woke {waits} times"


def test_exceptions_and_records_cross_unchanged(manager: DspStateManager) -> None:
    """Each typed exception arrives with its arguments, as the single-process handler raises it."""
    served, local = _opened(manager), SingleProcessMemoryStateHandler()
    policy = freeze_json({"@id": "urn:uuid:agreement", "permission": [{"action": "use", "nested": {"list": []}}]})
    assert isinstance(policy, MappingProxyType)
    agreement = AgreementRecord("urn:uuid:agreement", policy, "dataset", "provider", "party", "2026-12-10T00:00:00Z")
    record = replace(
        negotiation(),
        consumer_expires_at=NOW,
        agreement=agreement,
        delivery=DeliveryStatus(last_error="lost", retry_count=2, out_of_sync=False),
    )

    async def outcomes(handler: DspStateHandler) -> list[object]:
        await handler.register("w", os.getpid(), provider=SERVICE)
        stored = await handler.create_negotiation(record, **NO_LIMITS)
        assert stored == record == await handler.negotiation("provider")
        assert isinstance((await handler.negotiation("provider")).policy, MappingProxyType)
        failing: list[Callable[[], Awaitable[object]]] = [
            lambda: handler.negotiation("missing"),
            lambda: handler.create_negotiation(record, **NO_LIMITS),
            lambda: handler.reserve_negotiation(
                "provider", expected_states=frozenset({"OFFERED"}), transition="offer", token="w:1:offer"
            ),
            lambda: handler.get_or_create_transfer_for_consumer(transfer(), processes_per_party=1, processes=None),
        ]
        raised: list[object] = []
        for call in failing:
            try:
                await call()
            except Exception as error:  # every raised exception is compared
                raised.append((type(error), error.args))
        expired = await handler.reserve_expired(
            NOW, token_prefix="w:2:", limit=1, per_party_limit=1, pending=MappingProxyType({})
        )
        raised.append(expired)
        return raised

    served_outcomes, local_outcomes = asyncio.run(outcomes(served)), asyncio.run(outcomes(local))
    assert served_outcomes == local_outcomes
    kinds = [outcome[0] for outcome in served_outcomes[:4]]  # type: ignore[index]
    assert kinds == [KeyError, ValueError, TransitionRejected, ProcessLimitReached]


_WORKER = """
import asyncio, os, sys
from httk.serve.dsp.multiprocess import MultiprocessMemoryStateHandler
from httk.serve.dsp.models import NegotiationRecord, freeze_json

async def work() -> None:
    handler = MultiprocessMemoryStateHandler(sys.argv[1])
    await handler.open()
    await handler.register("c", os.getpid(), provider="https://provider.example/services/one")
    record = NegotiationRecord("child", "c", "https://consumer.example/callback", "REQUESTED", freeze_json({}), "party", None)
    await handler.create_negotiation(record, processes_per_party=None, processes=None, claim="c:1:agreement")

asyncio.run(work())
print("done", flush=True)
sys.stdin.read()
"""


def test_worker_processes_share_the_state_and_a_dead_workers_claim_is_recovered(manager: DspStateManager) -> None:
    """The manager watches each worker process through a pidfd: a killed worker is dead, and its claim recovered."""
    worker = subprocess.Popen(
        [sys.executable, "-c", _WORKER, _directory(manager)], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    handler = _opened(manager)
    recover = {
        "held_tokens": frozenset[str](),
        "held_claims": frozenset[str](),
        "claim_prefix": "a:1:recover:",
        "limit": 10,
        "per_party_limit": 10,
        "pending": {},
    }
    try:
        assert worker.stdout is not None and worker.stdout.readline() == b"done\n"
        asyncio.run(handler.register("a", os.getpid(), provider=SERVICE))
        assert asyncio.run(handler.negotiation("child")).claim == "c:1:agreement"
        assert asyncio.run(handler.recover("a", **recover)) == ()  # type: ignore[arg-type]
    finally:
        worker.kill()
        worker.wait()
    (recovered,) = asyncio.run(handler.recover("a", **recover))  # type: ignore[arg-type]
    assert (recovered.provider_pid, recovered.claim) == ("child", "a:1:recover:1:agreement")


def test_the_server_module_runs_once_with_warnings_as_errors() -> None:
    """The server's module is imported by no other, so running it never imports it twice (runpy warns then)."""
    assert "httk.serve.dsp.multiprocess" in sys.modules and "httk.serve.dsp._state_server" not in sys.modules
    directory = tempfile.mkdtemp()  # in the short TMPDIR, as a socket path must be short; the server removes it
    multiprocess._write_secret(directory, "authkey")
    environment = {**os.environ, "PYTHONWARNINGS": "error"}
    server = subprocess.Popen([*_SERVER, directory], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=environment)
    assert server.stdin is not None and server.stdout is not None
    try:
        assert server.stdout.readline() == b"ready\n"
    finally:
        server.stdin.close()
        assert server.wait(10) == 0
        shutil.rmtree(directory, ignore_errors=True)
    assert not os.path.exists(directory)


def test_a_manager_not_ready_in_time_is_killed_and_cleaned_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(multiprocess, "_READY_SECONDS", 0.001)
    started: list[subprocess.Popen[bytes]] = []
    popen = subprocess.Popen

    def recorded(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        started.append(popen(*args, **kwargs))  # type: ignore[call-overload]
        return started[-1]

    monkeypatch.setattr(subprocess, "Popen", recorded)
    with pytest.raises(RuntimeError, match="failed to start: it did not start in time"):
        DspStateManager().start()
    (server,) = started
    assert server.returncode == -signal.SIGKILL
    assert not os.path.exists(server.args[-1]) and DSP_STATE_MANAGER_VARIABLE not in os.environ  # type: ignore[index]


def test_a_forked_child_leaving_the_managers_block_leaves_the_manager_to_its_parent(
    manager: DspStateManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fork is simulated: the child holds a copy of the manager, and another process id."""
    directory, server = _directory(manager), manager._process
    assert server is not None
    child = copy.copy(manager)
    with monkeypatch.context() as forked:
        forked.setattr(os, "getpid", lambda: os.getppid())
        child.shutdown()
        child.__exit__(None, None, None)
    assert child.directory is None
    assert server.poll() is None and os.path.isdir(directory)
    assert os.environ[DSP_STATE_MANAGER_VARIABLE] == directory
    assert asyncio.run(_opened(manager).transfer_for_consumer("party", "consumer")) is None  # still serving


def test_a_directory_not_private_to_this_user_is_refused(
    manager: DspStateManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = _directory(manager)
    os.chmod(directory, 0o750)
    try:
        with pytest.raises(RuntimeError, match="cannot reach the DspStateManager.*not a directory private"):
            asyncio.run(MultiprocessMemoryStateHandler(directory).open())
        assert len(MultiprocessMemoryStateHandler(directory).shared_secret("anonymous-sessions")) == 32
        with pytest.raises(RuntimeError, match="not a directory private to this user"):
            MultiprocessMemoryStateHandler().raise_recorded_error()
    finally:
        os.chmod(directory, 0o700)


def test_concurrent_opens_make_one_connection(manager: DspStateManager, monkeypatch: pytest.MonkeyPatch) -> None:
    connect = MultiprocessMemoryStateHandler._connect
    connections: list[str] = []

    def counted(directory: str) -> object:
        connections.append(directory)
        return connect(directory)

    monkeypatch.setattr(MultiprocessMemoryStateHandler, "_connect", staticmethod(counted))
    handler = MultiprocessMemoryStateHandler(_directory(manager))

    async def exercise() -> None:
        await asyncio.gather(*(handler.open() for _open in range(5)))
        await handler.register("w", os.getpid(), provider=SERVICE)

    asyncio.run(exercise())
    assert len(connections) == 1


def test_a_closed_handler_lets_its_calls_complete_and_reopens(manager: DspStateManager) -> None:
    handler = _opened(manager)
    server = _server_pid(manager)

    async def close_in_flight() -> None:
        await handler.register("w", os.getpid(), provider=SERVICE)
        _stop(server)
        calls = [
            asyncio.ensure_future(handler.create_negotiation(negotiation(), **NO_LIMITS)),
            asyncio.ensure_future(handler.negotiation("provider")),
        ]
        await asyncio.sleep(0)  # both are submitted
        await handler.close()
        await handler.close()  # again: nothing happens
        with pytest.raises(RuntimeError, match="lifespan"):
            await handler.negotiation("provider")
        os.kill(server, signal.SIGCONT)
        created, read = await asyncio.gather(*calls)
        assert created == read

    try:
        asyncio.run(close_in_flight())
    finally:
        os.kill(server, signal.SIGCONT)
    asyncio.run(handler.open())  # in another event loop
    assert asyncio.run(handler.negotiation("provider")).state == "REQUESTED"


def test_by_default_a_lost_connection_is_logged_and_stops_this_worker(
    manager: DspStateManager, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    signals: list[tuple[int, int]] = []

    class RecordingOs:
        """The :mod:`os` the handler's module sees: the same, but recording the signals it sends."""

        def kill(self, pid: int, number: int) -> None:
            signals.append((pid, number))

        def __getattr__(self, name: str) -> object:
            return getattr(os, name)

    monkeypatch.setattr(multiprocess, "os", RecordingOs())
    handler = _opened(manager)
    manager.shutdown()
    with pytest.raises(RuntimeError, match="connection lost"):
        asyncio.run(handler.negotiation("provider"))
    assert signals == [(os.getpid(), signal.SIGTERM)]
    assert [record.levelname for record in caplog.records] == ["CRITICAL"]
    assert "DSP state manager connection lost: stopping this worker" in caplog.text
    with pytest.raises(RuntimeError, match="connection lost"):
        asyncio.run(handler.open())  # a lost handler is not opened again


def test_a_failure_of_the_manager_counts_as_a_lost_connection(manager: DspStateManager) -> None:
    lost: list[bool] = []
    handler = _opened(manager, on_lost=lambda: lost.append(True))

    def failed(*_args: object) -> None:
        raise RemoteError("the manager failed")

    assert handler._proxy is not None
    handler._proxy._callmethod = failed  # type: ignore[method-assign]
    for _call in range(2):
        with pytest.raises(RuntimeError, match="connection lost"):
            asyncio.run(handler.negotiation("provider"))
    assert lost == [True]


def test_concurrent_opens_in_one_event_loop_after_another_share_one_connection(manager: DspStateManager) -> None:
    handler = MultiprocessMemoryStateHandler(_directory(manager))

    async def opens() -> None:
        await asyncio.gather(*(handler.open() for _open in range(3)))
        assert await handler.transfer_for_consumer("party", "consumer") is None

    asyncio.run(opens())
    asyncio.run(handler.close())
    asyncio.run(opens())  # another event loop: nothing in the handler is bound to the first


def test_a_forked_child_opening_does_not_wait_for_its_parents_connection(
    manager: DspStateManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fork is simulated: the handler's module sees another process id while the parent's connection is held."""
    handler = MultiprocessMemoryStateHandler(_directory(manager))
    server = _server_pid(manager)

    class ForkedOs:
        def getpid(self) -> int:
            return os.getppid()

        def __getattr__(self, name: str) -> object:
            return getattr(os, name)

    async def exercise() -> None:
        _stop(server)
        parent = asyncio.ensure_future(handler.open())
        await asyncio.sleep(0)  # the parent's connection is being made, held by the stopped server
        with monkeypatch.context() as forked:
            forked.setattr(multiprocess, "os", ForkedOs())
            child = asyncio.ensure_future(handler.open())
            await asyncio.sleep(0)
            assert handler._connecting is not None and handler._connecting[0] == os.getppid()  # its own
            os.kill(server, signal.SIGCONT)
            await child
            assert handler._pid == os.getppid()
        # Sharing the child's memory in this simulation, the parent's late connection finds another installed.
        with pytest.raises(RuntimeError, match="closed while it was being opened"):
            await parent
        assert handler._pid == os.getppid()

    try:
        asyncio.run(exercise())
    finally:
        os.kill(server, signal.SIGCONT)


def _open_and_use_in_two_threads(handler: MultiprocessMemoryStateHandler) -> list[object]:
    """Open ``handler`` at once from two event loops in two threads, then make one call in each."""
    barrier = threading.Barrier(2)
    results: list[object] = []

    async def open_and_use() -> object:
        barrier.wait()
        await handler.open()
        return await handler.transfer_for_consumer("party", "consumer")

    threads = [threading.Thread(target=lambda: results.append(asyncio.run(open_and_use()))) for _thread in "ab"]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def test_event_loops_in_two_threads_opening_at_once_share_one_connection(manager: DspStateManager) -> None:
    for _round in range(10):
        handler = MultiprocessMemoryStateHandler(_directory(manager))
        assert _open_and_use_in_two_threads(handler) == [None, None]
        asyncio.run(handler.close())


def test_a_handler_closed_while_it_connects_refuses_its_waiters_and_opens_again(manager: DspStateManager) -> None:
    handler = MultiprocessMemoryStateHandler(_directory(manager))
    server = _server_pid(manager)

    async def exercise() -> None:
        _stop(server)
        waiters = [asyncio.ensure_future(handler.open()) for _waiter in range(2)]
        await asyncio.sleep(0)  # the connection is being made, held by the stopped server
        await handler.close()
        os.kill(server, signal.SIGCONT)
        for waiter in waiters:
            with pytest.raises(RuntimeError, match="closed while it was being opened"):
                await waiter
        await handler.open()
        assert await handler.transfer_for_consumer("party", "consumer") is None

    try:
        asyncio.run(exercise())
    finally:
        os.kill(server, signal.SIGCONT)


def test_a_failing_connection_logs_nothing_whether_its_waiters_were_cancelled_or_not(
    caplog: pytest.LogCaptureFixture,
) -> None:
    directory = tempfile.mkdtemp()  # in the short TMPDIR, as a socket path must be short
    mute = socket.socket(socket.AF_UNIX)
    try:
        multiprocess._write_secret(directory, "authkey")
        mute.bind(os.path.join(directory, "socket"))
        mute.listen(1)  # accepts, then never answers the handshake

        async def exercise() -> None:
            handler = MultiprocessMemoryStateHandler(directory)
            waiter = asyncio.ensure_future(handler.open())
            await asyncio.sleep(0.05)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            connection, _address = mute.accept()
            connection.close()  # the connection now fails, with no one waiting for it
            for _round in range(100):
                await asyncio.sleep(0.01)
                if handler._connecting is not None and handler._connecting[2].done():
                    break
            await asyncio.sleep(0.05)
            del handler  # with it, its failed connection: anything unretrieved is logged as it is collected
            gc.collect()

        async def two_waiting() -> None:
            failing = MultiprocessMemoryStateHandler(os.path.join(directory, "gone"))
            for outcome in await asyncio.gather(failing.open(), failing.open(), return_exceptions=True):
                assert isinstance(outcome, RuntimeError)
            gc.collect()

        asyncio.run(exercise())
        asyncio.run(two_waiting())
        gc.collect()
        assert [record for record in caplog.records if record.levelname in ("ERROR", "CRITICAL")] == []
    finally:
        mute.close()
        shutil.rmtree(directory, ignore_errors=True)
