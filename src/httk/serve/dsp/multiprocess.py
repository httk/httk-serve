"""DSP state shared by the worker processes of one server through a state manager process."""

import asyncio
import logging
import os
import secrets
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta
from multiprocessing import AuthenticationError
from multiprocessing.managers import BaseProxy, RemoteError
from types import TracebackType
from typing import Any, Self

import anyio
import anyio.lowlevel

from ._state_manager import _StateManager
from .errors import ProcessKind
from .models import AgreementRecord, NegotiationRecord, TransferRecord
from .state import ClaimUnchanged, DspStateHandler

_LOGGER = logging.getLogger(__name__)

DSP_STATE_MANAGER_VARIABLE = "HTTK_SERVE_DSP_STATE_MANAGER"
"""Environment variable naming the private directory of the running :class:`DspStateManager`."""

_SECRET_NAMES = frozenset({"anonymous-sessions"})
_SECRET_BYTES = 32
_SOCKET_PATH_MAX = 107 if sys.platform.startswith("linux") else 103
"""Longest ``AF_UNIX`` socket path in bytes: ``sun_path`` holds 108 bytes on Linux, 104 elsewhere, with a NUL."""
_READY_SECONDS = 30.0
_EXIT_SECONDS = 10.0

_LOST = "DSP state manager connection lost"
_NOT_OPEN = (
    "the MultiprocessMemoryStateHandler is not open: the DSP application's lifespan opens it, connecting to "
    "the DspStateManager, so the lifespan must run: compose the application with compose_asgi_apps (a "
    "Starlette Mount does not run it) and keep the server's lifespan on; or pass "
    "state=SingleProcessMemoryStateHandler() for a server of one process"
)


class _ConnectionLost(RuntimeError):
    """Report that the handler's connection to the manager is lost, which ``on_lost`` has already been told."""


_secret_errors: list[str] = []
"""Why :meth:`MultiprocessMemoryStateHandler.shared_secret` returned a random key, for any handler to report."""


def _check_private(directory: str) -> None:
    """Require that ``directory`` is a directory of this user that no one else may use.

    :param directory: Directory to check.
    :raises PermissionError: If it is not.
    """
    status = os.lstat(directory)
    if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.geteuid() or status.st_mode & 0o077:
        raise PermissionError(f"{directory!r} is not a directory private to this user")


def _write_secret(directory: str, name: str) -> None:
    """Create ``directory/name`` readable by its owner only, holding 32 random bytes."""
    descriptor = os.open(os.path.join(directory, name), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "wb") as file:
        file.write(secrets.token_bytes(_SECRET_BYTES))


class DspStateManager:
    """Run the DSP state manager process that the worker processes of one server share.

    Use it around the server in the parent process, which then exports
    :data:`DSP_STATE_MANAGER_VARIABLE` to the workers it starts::

        if __name__ == "__main__":
            with DspStateManager():
                uvicorn.run("my.app:factory", factory=True, workers=10)

    The manager is a plain subprocess (``python -m httk.serve.dsp._state_server``)
    serving one in-memory state core on a Unix socket in a private directory
    (``0700``) created with :func:`tempfile.mkdtemp`. The directory holds the
    socket, the connection key ``authkey`` and the shared secret
    ``anonymous-sessions``, each readable by the server's user only: that user's
    processes are trusted, and the traffic is pickles produced only by them.
    No secret goes into the environment. Gunicorn is not supported.

    The manager ignores ``SIGINT``, ``SIGTERM`` and ``SIGHUP``, so that it
    outlives the workers draining, and exits, removing the directory, when its
    standard input reaches end of file: at :meth:`shutdown`, or when this
    process dies. If it exits without a shutdown, this process logs it and
    sends itself ``SIGTERM``, so that the server stops rather than serve the DSP
    without state. A hung manager hangs the workers' state calls: only its
    death is detected.
    """

    def __init__(self) -> None:
        self._process: subprocess.Popen[bytes] | None = None
        self._directory: str | None = None
        self._watcher: threading.Thread | None = None
        self._disarmed = threading.Event()
        self._owner = 0

    @property
    def directory(self) -> str | None:
        """Private directory of the running manager, or ``None`` when it does not run."""
        return self._directory

    def start(self) -> None:
        """Start the manager, wait until it listens, and export its directory to the environment.

        :raises RuntimeError: If :data:`DSP_STATE_MANAGER_VARIABLE` is already
            set, this manager already runs, the socket path would be too long,
            or the manager fails to start within 30 s.
        """
        if self._process is not None:
            raise RuntimeError("the DSP state manager already runs")
        if DSP_STATE_MANAGER_VARIABLE in os.environ:
            raise RuntimeError(
                f"{DSP_STATE_MANAGER_VARIABLE} is already set: a DspStateManager already serves this process"
            )
        directory = tempfile.mkdtemp(prefix="httk-dsp-state-")
        process: subprocess.Popen[bytes] | None = None
        try:
            socket = os.path.join(directory, "socket")
            if len(os.fsencode(socket)) > _SOCKET_PATH_MAX:
                raise RuntimeError(
                    f"the DSP state manager socket path {socket!r} exceeds the {_SOCKET_PATH_MAX}-byte limit "
                    "of Unix sockets: set TMPDIR to a shorter directory"
                )
            _write_secret(directory, "authkey")
            _write_secret(directory, "anonymous-sessions")
            process = subprocess.Popen(
                [sys.executable, "-P", "-m", "httk.serve.dsp._state_server", directory],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
            assert process.stdout is not None
            ready, _, _ = select.select([process.stdout], [], [], _READY_SECONDS)
            line = process.stdout.readline() if ready else b""
            process.stdout.close()
            if line != b"ready\n":
                reason = line.decode(errors="replace").strip()
                if not reason:
                    reason = "it did not start in time" if not ready else f"it exited with {process.wait()}"
                raise RuntimeError(f"the DSP state manager failed to start: {reason}")
        except BaseException:
            if process is not None:
                process.kill()
                process.wait()
            shutil.rmtree(directory, ignore_errors=True)
            raise
        self._process, self._directory, self._owner = process, directory, os.getpid()
        self._disarmed = threading.Event()
        self._watcher = threading.Thread(
            target=self._watch, args=(process, directory, self._disarmed), name="httk-dsp-state-watcher", daemon=True
        )
        self._watcher.start()
        os.environ[DSP_STATE_MANAGER_VARIABLE] = directory

    @staticmethod
    def _watch(process: subprocess.Popen[bytes], directory: str, disarmed: threading.Event) -> None:
        """Wait for the manager to exit; unless it was shut down, remove its directory and stop this process.

        The directory goes first: a process stopped by ``SIGTERM`` may never
        leave the manager's block.
        """
        code = process.wait()
        if not disarmed.is_set():
            _LOGGER.critical("the DSP state manager exited unexpectedly (status %s): stopping this server", code)
            shutil.rmtree(directory, ignore_errors=True)
            os.kill(os.getpid(), signal.SIGTERM)

    def shutdown(self) -> None:
        """Stop the manager, remove its directory and unset the variable; stopping a stopped manager does nothing.

        The manager is asked to stop by closing its standard input, and is
        killed if it has not exited within 10 s. In a process forked from the
        one that started it, this only forgets the manager, which stays with
        its parent.
        """
        process, directory, watcher = self._process, self._directory, self._watcher
        self._process = self._directory = self._watcher = None
        if process is None or directory is None or self._owner != os.getpid():
            return
        self._disarmed.set()
        try:
            if process.stdin is not None:
                process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(_EXIT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if watcher is not None:
            watcher.join()
        shutil.rmtree(directory, ignore_errors=True)
        if os.environ.get(DSP_STATE_MANAGER_VARIABLE) == directory:
            del os.environ[DSP_STATE_MANAGER_VARIABLE]

    def __enter__(self) -> Self:
        """Start the manager.

        :return: This manager.
        """
        self.start()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: TracebackType | None
    ) -> None:
        """Shut the manager down.

        :param exc_type: Exception type leaving the block, if any.
        :param exc_value: Exception leaving the block, if any.
        :param traceback: Its traceback, if any.
        """
        self.shutdown()


def _default_on_lost() -> None:
    """Log the lost manager and stop this worker with ``SIGTERM``."""
    _LOGGER.critical("%s: stopping this worker", _LOST)
    os.kill(os.getpid(), signal.SIGTERM)


async def _complete[T](future: Future[T] | asyncio.Future[T]) -> T:
    """Await a call already submitted to a thread; once started, it completes even if cancelled.

    The call runs on a handler's thread, or on the event loop's default executor,
    as a plain future of :meth:`~asyncio.loop.run_in_executor` that no task wraps.

    Design S1 (cancellation): if the awaiting task is cancelled meanwhile, keep
    waiting until the call is done and then re-raise the cancellation, so that a
    caller knows the call either did not happen or happened with an unknown result.
    The wait is shielded from anyio cancel scopes, whose cancellation is delivered
    once the call is done; a native :meth:`asyncio.Task.cancel` passes the shield,
    so each one wakes the wait once, and the first is raised once the call is done.
    """
    waiting = asyncio.wrap_future(future)
    cancellation: asyncio.CancelledError | None = None
    with anyio.CancelScope(shield=True):
        while not waiting.done():
            try:
                await asyncio.wait((waiting,))  # unlike awaiting it, this never cancels ``waiting``
            except asyncio.CancelledError as error:
                cancellation = cancellation or error
    if not waiting.cancelled():
        waiting.exception()  # retrieved, so that asyncio does not log it when a cancellation is raised instead
    if cancellation is not None:
        raise cancellation
    await anyio.lowlevel.checkpoint_if_cancelled()  # the cancellation of an anyio cancel scope, held meanwhile
    return waiting.result()


class MultiprocessMemoryStateHandler(DspStateHandler):
    """Hold the DSP processes in the :class:`DspStateManager` process that the server's workers share.

    Each call is one call to the manager, made on a thread of this handler's
    own, so that the handler holds one connection. A call that has started
    always completes: if its awaiting task is cancelled meanwhile, the handler
    waits for the result and then re-raises the cancellation. A hung manager
    hangs the calls.

    The handler connects at :meth:`open`, which the lifespan of the
    application of :func:`~httk.serve.dsp.api.create_dsp_app` calls, so that
    lifespan must run (a Starlette ``Mount`` does not run it;
    :func:`~httk.serve.compose_asgi_apps` does); a call raises
    :class:`RuntimeError` before. A
    connection lost later calls ``on_lost`` once and raises
    :class:`RuntimeError` from that call and every later one.

    :param directory: Private directory of the manager; ``None`` reads it from
        :data:`DSP_STATE_MANAGER_VARIABLE` when it is needed.
    :param on_lost: Called once, on the handler's thread, when the connection
        is lost; by default it logs at CRITICAL and sends this process ``SIGTERM``.
    """

    def __init__(self, directory: str | None = None, *, on_lost: Callable[[], None] | None = None) -> None:
        self._directory = directory
        self._on_lost = on_lost or _default_on_lost
        self._executor: ThreadPoolExecutor | None = None
        self._proxy: BaseProxy | None = None
        self._pid = 0
        self._lost = False
        # The connection being made: the process making it, its thread and the call; loop-neutral, so shared.
        self._connecting: tuple[int, ThreadPoolExecutor, Future[BaseProxy]] | None = None
        # Guards opening and closing across threads and event loops; the process owning it, as a fork needs its own.
        self._opening = (os.getpid(), threading.Lock())

    @classmethod
    def from_environment(cls) -> Self:
        """Return a handler of the manager :data:`DSP_STATE_MANAGER_VARIABLE` names; it reads the variable only later.

        :return: Unopened handler, which never raises here.
        """
        return cls()

    def _manager_directory(self) -> str | None:
        """Return the manager's directory, given or from the environment."""
        return self._directory if self._directory is not None else os.environ.get(DSP_STATE_MANAGER_VARIABLE)

    def shared_secret(self, name: str) -> bytes:
        """Return a secret the manager shares with every worker; this never raises.

        Without the manager's directory, for a missing secret, one shorter
        than 32 bytes, or a name other than ``anonymous-sessions``, it returns
        a random 32-byte key instead and records the error, so that
        :meth:`raise_recorded_error` of any handler raises it.

        :param name: Secret name: ``anonymous-sessions``.
        :return: The secret, or a random key.
        """
        directory = self._manager_directory()
        try:
            if name not in _SECRET_NAMES:
                raise ValueError(f"unknown shared secret {name!r}")
            if directory is None:
                raise ValueError(f"{DSP_STATE_MANAGER_VARIABLE} is not set: no DspStateManager serves this process")
            _check_private(directory)
            with open(os.path.join(directory, name), "rb") as file:
                secret = file.read()
            if len(secret) < _SECRET_BYTES:
                raise ValueError(f"the shared secret {name!r} is shorter than {_SECRET_BYTES} bytes")
        except (OSError, ValueError) as error:  # PermissionError, for a directory that is not private, too
            _secret_errors.append(f"cannot read the DSP shared secret {name!r}: {error}")
            return secrets.token_bytes(_SECRET_BYTES)
        return secret

    def raise_recorded_error(self) -> None:
        """Raise the first error :meth:`shared_secret` recorded in this process, by any handler.

        :raises RuntimeError: If a shared secret was replaced by a random key.
        """
        if _secret_errors:
            raise RuntimeError(_secret_errors[0])

    async def open(self) -> None:
        """Connect to the manager; opening an open handler does nothing.

        Concurrent calls, from any event loops, await one connection. A
        cancelled call leaves the connection being made for the next call to
        take up.

        :raises RuntimeError: If no manager directory is known, the manager
            cannot be reached or its directory is not private to this user,
            the connection was lost, or the handler was closed meanwhile.
        """
        if self._lost:
            raise _ConnectionLost(_LOST)
        with self._lock():
            if self._executor is not None and self._pid == os.getpid():
                return
            connecting = self._connecting
            if connecting is None or connecting[0] != os.getpid():  # none yet, or one of the process this forked from
                directory = self._manager_directory()
                if directory is None:
                    raise RuntimeError(
                        f"{DSP_STATE_MANAGER_VARIABLE} is not set: run the server inside `with DspStateManager():`, "
                        "or pass state=SingleProcessMemoryStateHandler() for a server of one process"
                    )
                executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="httk-dsp-state")
                connecting = self._connecting = (os.getpid(), executor, executor.submit(self._connect, directory))
        _pid, executor, future = connecting
        waiting = asyncio.wrap_future(future)
        waiting.add_done_callback(lambda done: done.cancelled() or done.exception())  # retrieved, if nobody waits
        try:
            # Shielded: a waiter cancelled leaves the connection to the others; it changes no state. Not
            # asyncio.shield, which since Python 3.14.7 logs a failure that ends a future after its waiter left.
            await asyncio.wait((waiting,))
            proxy = waiting.result()
        except asyncio.CancelledError:
            raise
        except BaseException as error:
            with self._lock():
                if self._connecting is connecting:
                    self._connecting = None
                    executor.shutdown(wait=False)
            if isinstance(error, OSError | EOFError | AuthenticationError | RemoteError):
                raise RuntimeError(f"cannot reach the DspStateManager: {error}") from error
            raise
        with self._lock():
            if self._connecting is connecting:
                self._connecting = None
                self._executor, self._proxy, self._pid = executor, proxy, os.getpid()
            elif self._executor is not executor:
                raise RuntimeError("the MultiprocessMemoryStateHandler was closed while it was being opened")

    def _lock(self) -> threading.Lock:
        """Return the lock guarding opening and closing, a new one in a process forked from the one that made it."""
        pid, lock = self._opening
        if pid != os.getpid():
            lock = threading.Lock()
            self._opening = (os.getpid(), lock)
        return lock

    @staticmethod
    def _connect(directory: str) -> BaseProxy:
        """Connect to the manager and create the proxy of its core, on the handler's thread."""
        _check_private(directory)
        with open(os.path.join(directory, "authkey"), "rb") as file:
            authkey = file.read()
        manager = _StateManager(address=os.path.join(directory, "socket"), authkey=authkey)
        manager.connect()
        return manager.state()

    async def close(self) -> None:
        """Let the calls in flight complete and release the connection; closing a closed handler does nothing."""
        with self._lock():
            executor, proxy, connecting = self._executor, self._proxy, self._connecting
            self._executor = self._proxy = self._connecting = None
        if connecting is not None and connecting[0] == os.getpid():
            connecting[1].shutdown(wait=False)
        if executor is not None and proxy is not None and self._pid == os.getpid():
            # Release the manager's reference on the handler's thread, never blocking the event loop.
            executor.submit(proxy._close)  # type: ignore[attr-defined]
            executor.shutdown(wait=False)

    def _remote(self, proxy: BaseProxy, name: str, args: tuple[object, ...], kwargs: dict[str, object]) -> Any:
        """Call the core's method ``name`` through ``proxy``, on the handler's thread."""
        if self._lost:
            raise _ConnectionLost(_LOST)
        try:
            return proxy._callmethod(name, args, kwargs)
        # BrokenPipeError, ConnectionRefusedError, ConnectionResetError; RemoteError: the manager failed.
        except (EOFError, OSError, RemoteError) as error:
            self._lost = True
            self._on_lost()
            raise _ConnectionLost(_LOST) from error

    async def _call(self, name: str, *args: object, **kwargs: object) -> Any:
        """Submit one call to the handler's thread before any suspension, then await its completion."""
        executor, proxy = self._executor, self._proxy
        if executor is None or proxy is None or self._pid != os.getpid():
            raise RuntimeError(_NOT_OPEN)
        # Submitted before the first await (design S4, adapter start order): anyio cancels at every await.
        return await _complete(executor.submit(self._remote, proxy, name, args, kwargs))

    async def create_negotiation(
        self,
        record: NegotiationRecord,
        *,
        processes_per_party: int | None,
        processes: int | None,
        claim: str | None = None,
    ) -> NegotiationRecord:
        """Store a new negotiation process."""
        return await self._call(
            "create_negotiation", record, processes_per_party=processes_per_party, processes=processes, claim=claim
        )

    async def get_or_create_transfer_for_consumer(
        self,
        record: TransferRecord,
        *,
        processes_per_party: int | None,
        processes: int | None,
        claim: str | None = None,
    ) -> tuple[TransferRecord, bool]:
        """Atomically recover or store one transfer for a party's consumer process ID."""
        return await self._call(
            "get_or_create_transfer_for_consumer",
            record,
            processes_per_party=processes_per_party,
            processes=processes,
            claim=claim,
        )

    async def transfer_for_consumer(self, consumer: str, consumer_pid: str) -> TransferRecord | None:
        """Return a party's transfer identified by its consumer process ID."""
        return await self._call("transfer_for_consumer", consumer, consumer_pid)

    async def negotiation(self, provider_pid: str) -> NegotiationRecord:
        """Return one negotiation snapshot."""
        return await self._call("negotiation", provider_pid)

    async def transfer(self, provider_pid: str) -> TransferRecord:
        """Return one transfer snapshot."""
        return await self._call("transfer", provider_pid)

    async def agreement(self, consumer: str, agreement_id: str) -> tuple[AgreementRecord, bool] | None:
        """Return a party's acknowledged agreement and whether it is valid."""
        return await self._call("agreement", consumer, agreement_id)

    async def reserve_expired(
        self, now: datetime, *, token_prefix: str, limit: int, per_party_limit: int, pending: Mapping[str, int]
    ) -> tuple[tuple[tuple[NegotiationRecord, str], ...], tuple[tuple[TransferRecord, str], ...]]:
        """Reserve the termination of the open processes whose consumer can no longer authenticate."""
        return await self._call(
            "reserve_expired",
            now,
            token_prefix=token_prefix,
            limit=limit,
            per_party_limit=per_party_limit,
            pending=dict(pending),
        )

    async def evict_expired(
        self, cutoff: datetime, *, keep: frozenset[tuple[ProcessKind, str]] = frozenset()
    ) -> tuple[int, frozenset[tuple[ProcessKind, str]]]:
        """Remove every process, in any state, whose consumer expired at or before ``cutoff``."""
        return await self._call("evict_expired", cutoff, keep=keep)

    async def evict_retained(
        self,
        now: datetime,
        *,
        terminal_retention: timedelta,
        agreement_retention: timedelta,
        keep: frozenset[tuple[ProcessKind, str]] = frozenset(),
    ) -> int:
        """Remove the terminal processes that their retention no longer keeps."""
        return await self._call(
            "evict_retained",
            now,
            terminal_retention=terminal_retention,
            agreement_retention=agreement_retention,
            keep=keep,
        )

    async def reserve_negotiation(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        transition: str,
        token: str,
        claim: str | None = None,
        durable: bool = False,
    ) -> tuple[NegotiationRecord, str]:
        """Reserve an outbound negotiation transition until it is settled."""
        return await self._call(
            "reserve_negotiation",
            provider_pid,
            expected_states=expected_states,
            transition=transition,
            token=token,
            claim=claim,
            durable=durable,
        )

    async def reserve_transfer(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        transition: str,
        token: str,
        data_credential_sha256: str | None = None,
        claim: str | None = None,
    ) -> tuple[TransferRecord, str]:
        """Reserve an outbound transfer transition until it is settled."""
        return await self._call(
            "reserve_transfer",
            provider_pid,
            expected_states=expected_states,
            transition=transition,
            token=token,
            data_credential_sha256=data_credential_sha256,
            claim=claim,
        )

    async def data_credential_transfer(self, data_credential_sha256: str) -> tuple[TransferRecord, bool] | None:
        """Return the transfer one of whose data credentials has this digest."""
        return await self._call("data_credential_transfer", data_credential_sha256)

    async def release_transfer(
        self, provider_pid: str, token: str, *, claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED
    ) -> bool:
        """End an outbound transfer reservation that changes nothing, as if it was never made."""
        return await self._call("release_transfer", provider_pid, token, claim=claim)

    async def release_negotiation(
        self, provider_pid: str, token: str, *, claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED
    ) -> bool:
        """End an outbound negotiation reservation that changes nothing, as if it was never made."""
        return await self._call("release_negotiation", provider_pid, token, claim=claim)

    async def commit_negotiation(
        self,
        provider_pid: str,
        token: str,
        *,
        state: str,
        agreement: AgreementRecord | None,
        now: datetime | None = None,
    ) -> bool:
        """Commit an acknowledged negotiation callback when its token still matches."""
        return await self._call("commit_negotiation", provider_pid, token, state=state, agreement=agreement, now=now)

    async def commit_transfer(self, provider_pid: str, token: str, *, state: str, now: datetime | None = None) -> bool:
        """Commit an acknowledged transfer callback when its token still matches."""
        return await self._call("commit_transfer", provider_pid, token, state=state, now=now)

    async def fail_negotiation(
        self,
        provider_pid: str,
        token: str,
        *,
        detail: str,
        retries: int,
        state: str | None = None,
        now: datetime | None = None,
        claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED,
    ) -> bool:
        """Record an unacknowledged negotiation callback failure."""
        return await self._call(
            "fail_negotiation", provider_pid, token, detail=detail, retries=retries, state=state, now=now, claim=claim
        )

    async def fail_transfer(
        self,
        provider_pid: str,
        token: str,
        *,
        detail: str,
        retries: int,
        state: str | None = None,
        now: datetime | None = None,
        claim: str | None | ClaimUnchanged = ClaimUnchanged.UNCHANGED,
    ) -> bool:
        """Record an unacknowledged transfer callback failure."""
        return await self._call(
            "fail_transfer", provider_pid, token, detail=detail, retries=retries, state=state, now=now, claim=claim
        )

    async def receive_negotiation(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        state: str,
        now: datetime | None = None,
        claim: str | None = None,
    ) -> NegotiationRecord:
        """Commit an inbound negotiation transition atomically."""
        return await self._call(
            "receive_negotiation", provider_pid, expected_states=expected_states, state=state, now=now, claim=claim
        )

    async def receive_transfer(
        self,
        provider_pid: str,
        *,
        expected_states: frozenset[str],
        state: str,
        now: datetime | None = None,
        claim: str | None = None,
    ) -> TransferRecord:
        """Commit an inbound transfer transition atomically."""
        return await self._call(
            "receive_transfer", provider_pid, expected_states=expected_states, state=state, now=now, claim=claim
        )

    async def claim_transfer_replay(self, provider_pid: str, *, start_claim: str, repeat_claim: str) -> str | None:
        """Claim the start a repeated transfer request is owed, if it is owed one."""
        return await self._call(
            "claim_transfer_replay", provider_pid, start_claim=start_claim, repeat_claim=repeat_claim
        )

    async def disown(self, kind: ProcessKind, provider_pid: str, claim: str) -> bool:
        """Clear a process's claim if it is still ``claim``."""
        return await self._call("disown", kind, provider_pid, claim)

    async def voids_due(self) -> tuple[NegotiationRecord, ...]:
        """Return the negotiations whose stored agreement's void is due."""
        return await self._call("voids_due")

    async def void_done(self, provider_pid: str) -> bool:
        """Record that the void of a negotiation's stored agreement is written, clearing ``void_due``."""
        return await self._call("void_done", provider_pid)

    async def register(self, worker: str, pid: int, *, provider: str) -> None:
        """Register a worker lifetime, before it creates any ownership."""
        await self._call("register", worker, pid, provider=provider)

    async def retire(self, worker: str) -> None:
        """End a worker lifetime; its reservations and claims are orphaned from now on."""
        await self._call("retire", worker)

    async def recover(
        self,
        worker: str,
        *,
        held_tokens: frozenset[str],
        held_claims: frozenset[str],
        claim_prefix: str,
        limit: int,
        per_party_limit: int,
        pending: Mapping[str, int],
    ) -> tuple[NegotiationRecord | TransferRecord, ...]:
        """Settle the orphaned reservations and claims, in one step, handing ``worker`` the automatic steps owed."""
        return await self._call(
            "recover",
            worker,
            held_tokens=held_tokens,
            held_claims=held_claims,
            claim_prefix=claim_prefix,
            limit=limit,
            per_party_limit=per_party_limit,
            pending=dict(pending),
        )


__all__ = ["DSP_STATE_MANAGER_VARIABLE", "DspStateManager", "MultiprocessMemoryStateHandler"]
