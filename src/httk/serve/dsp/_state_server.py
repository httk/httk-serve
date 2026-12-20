"""The DSP state manager server: one in-memory state core served to the workers over a Unix socket.

Run as ``python -m httk.serve.dsp._state_server DIR`` by
:class:`~httk.serve.dsp.multiprocess.DspStateManager`, which owns ``DIR``. The
server listens on ``DIR/socket`` with the key in ``DIR/authkey``, prints
``ready`` (or why it cannot listen) on its standard output, and exits, removing
``DIR``, when its standard input reaches end of file: when the parent closes
it, or dies.
"""

import os
import shutil
import signal
import sys
import threading
import time

from ._state_manager import _StateManager

_REFRESH_SECONDS = 3600.0


def _refresh(directory: str) -> None:
    """Touch the directory and its files hourly, so that temporary-file ageing never removes them."""
    while True:
        time.sleep(_REFRESH_SECONDS)
        for name in (".", *os.listdir(directory)):
            try:
                os.utime(os.path.join(directory, name))
            except OSError:
                pass


def _exit_at_end_of_input(directory: str) -> None:
    """Wait for the end of standard input, then remove ``directory`` and exit the process at once."""
    while sys.stdin.buffer.read(65536):
        pass
    shutil.rmtree(directory, ignore_errors=True)
    os._exit(0)


def main(directory: str) -> None:
    """Serve the state core from ``directory`` until standard input reaches end of file.

    :param directory: Private directory holding ``authkey``; the socket is created in it.
    """
    # Outlive a signal to the process group or a terminal hangup while the workers drain.
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, signal.SIG_IGN)
    with open(os.path.join(directory, "authkey"), "rb") as file:
        authkey = file.read()
    address = os.path.join(directory, "socket")
    try:
        server = _StateManager(address=address, authkey=authkey).get_server()
    except OSError as error:
        print(f"cannot listen at {address}: {error}", flush=True)
        sys.exit(1)
    # The server's own reference to the one core: a worker's last proxy going never drops it while another connects.
    server.create(None, "state")  # type: ignore[arg-type]  # the connection argument is unused
    print("ready", flush=True)
    os.dup2(2, 1)  # nothing reads standard output any more
    threading.Thread(target=_exit_at_end_of_input, args=(directory,), daemon=True).start()
    threading.Thread(target=_refresh, args=(directory,), daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main(sys.argv[1])
