"""Route classification and the uniform errors of the DSP negotiation and transfer areas."""

from typing import Literal, NamedTuple

from ..jsondata import JsonValue
from .config import DSP_VERSION
from .models import DspProtocolError, ErrorKind, error_document

type ProcessKind = Literal["negotiation", "transfer"]
"""The DSP areas whose endpoints address stateful processes."""


class DspRoute(NamedTuple):
    """The DSP area of a request path, as :func:`classify_route` determines it.

    :param kind: DSP error kind of the route's area.
    :param provider_pid: For a process area, the segment after the area name,
        which the router binds as the provider process identifier; ``""`` when
        absent or outside a process area.
    :param creation: Whether the path is exactly a process area's creation path,
        ``/<version>/negotiations/request`` or ``/<version>/transfers/request``.
    """

    kind: ErrorKind
    provider_pid: str
    creation: bool


def route_path(path: str, root_path: str = "") -> str:
    """Return a request path relative to the mount prefix of the serving application.

    The prefix is removed only when it ends at a segment boundary of ``path``; a
    server that already passes the route-relative path keeps it unchanged. A
    trailing ``/`` of the prefix is ignored: Starlette's ``Mount`` sets one when
    the path ends in a newline, which its ``$`` pattern anchor admits.

    :param path: Decoded request path.
    :param root_path: Mount prefix of the serving application.
    :return: The route-relative path.
    """
    root_path = root_path.rstrip("/")
    if root_path and (path == root_path or path.startswith(root_path + "/")):
        return path[len(root_path) :]
    return path


def classify_route(path: str, root_path: str = "") -> DspRoute:
    """Classify a request path by the DSP area its route belongs to.

    The route-relative path (see :func:`route_path`) belongs to a process area
    when its first segments are exactly the DSP version and ``negotiations`` or
    ``transfers``.

    :param path: Decoded request path.
    :param root_path: Mount prefix of the serving application.
    :return: The route's area, provider process segment and creation flag.
    """
    path = route_path(path, root_path)
    segments = path.split("/")[1:] if path.startswith("/") else []
    if len(segments) < 2 or segments[0] != DSP_VERSION:
        return DspRoute("catalog", "", False)
    provider_pid = segments[2] if len(segments) > 2 else ""
    creation = segments[2:] == ["request"]
    if segments[1] == "negotiations":
        return DspRoute("negotiation", provider_pid, creation)
    if segments[1] == "transfers":
        return DspRoute("transfer", provider_pid, creation)
    return DspRoute("catalog", "", False)


class _RetryAfter(DspProtocolError):
    """A ``429`` refusal answered with its own ``Retry-After`` rather than the default 30 seconds.

    :param kind: DSP area whose error document is emitted.
    :param detail: Fixed human-readable failure reason.
    :param code: Machine-readable DSP error code.
    :param retry_after: ``Retry-After`` value, in whole seconds.
    """

    def __init__(self, kind: ErrorKind, detail: str, *, code: str, retry_after: int) -> None:
        super().__init__(kind, 429, detail, code=code)
        self.retry_after = retry_after


class _AuthorizationExpired(DspProtocolError):
    """The ``401`` refusal of a consumer message whose party expired while it waited for a callback in flight.

    The application of :func:`~httk.serve.dsp.api.create_dsp_app` answers it
    with the authenticator's challenge to the request's authorization, as its
    gate answers an expired party.

    :param kind: Process area.
    """

    def __init__(self, kind: ProcessKind) -> None:
        super().__init__(
            kind,
            401,
            "the consumer's authorization expired",
            code="authorization-expired",
            provider_pid="",
            consumer_pid="",
        )


def _has_control_character(text: str) -> bool:
    """Return whether ``text`` contains a C0 control character or DEL."""
    return any(ord(character) < 0x20 or ord(character) == 0x7F for character in text)


def process_error_document(
    kind: ProcessKind, reason: str, code: str, provider_pid: str = "", consumer_pid: str = ""
) -> dict[str, JsonValue]:
    """Build a negotiation or transfer error document that echoes nothing from the request.

    ``providerPid`` and ``consumerPid`` may be only the identifiers stored on a
    process the authenticated party owns, which the server generated or that
    party chose itself; otherwise they are ``""``.

    :param kind: Process area.
    :param reason: Fixed human-readable failure reason.
    :param code: Machine-readable DSP error code.
    :param provider_pid: Stored ``providerPid`` of the party's own process, or ``""``.
    :param consumer_pid: Stored ``consumerPid`` of the party's own process, or ``""``.
    :return: Fresh error document.
    """
    return error_document(kind, reason, code=code, provider_pid=provider_pid, consumer_pid=consumer_pid)


def process_not_found(kind: ProcessKind) -> DspProtocolError:
    """Return the one uniform not-found error of a negotiation or transfer endpoint.

    The same error answers, for an authenticated party, an unknown process, a
    process owned by another party, an unknown or foreign agreement, and an
    unrouted path under a process area, so none of these cases can be told
    apart. It depends only on the area: ``providerPid`` and ``consumerPid``
    are both ``""``.

    :param kind: Process area.
    :return: 404 ``not-found`` error with a fixed reason and empty process identifiers.
    """
    return DspProtocolError(kind, 404, "not found", code="not-found", provider_pid="", consumer_pid="")


def authentication_failed(kind: ProcessKind, *, status_code: int, code: str, reason: str) -> DspProtocolError:
    """Return the error of a negotiation or transfer request that authenticates no party.

    Like :func:`process_not_found`, it depends only on the area and the
    authenticator's answer, so it reveals nothing about whether the process
    exists, and its process identifiers are ``""``.

    :param kind: Process area.
    :param status_code: ``401``, or ``400`` for a malformed request.
    :param code: Authenticator's error code.
    :param reason: Authenticator's reason.
    :return: Error with empty process identifiers.
    """
    return DspProtocolError(kind, status_code, reason, code=code, provider_pid="", consumer_pid="")


__all__ = [
    "DspRoute",
    "ProcessKind",
    "authentication_failed",
    "classify_route",
    "process_error_document",
    "process_not_found",
    "route_path",
]
