"""The manager class the DSP state server and its worker clients share, serving one in-memory state core."""

from collections.abc import Callable
from multiprocessing.managers import BaseManager, BaseProxy

from .state import _MemoryStateCore

_CORE = _MemoryStateCore()
"""The one state core of the server process, which every worker's proxy refers to."""


def _state() -> _MemoryStateCore:
    """Return the process-global core: every proxy created by a worker refers to this one object."""
    return _CORE


class _StateManager(BaseManager):
    """Manager serving the typeid ``state``; the server and the workers' clients share this class."""

    state: Callable[[], BaseProxy]
    """Create a proxy of the served core (a method added by :meth:`register`)."""


_StateManager.register("state", callable=_state, proxytype=BaseProxy)
