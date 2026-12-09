"""Route classification and the uniform errors of the DSP negotiation and transfer areas."""

from typing import Literal, NamedTuple

from httk.serve.http.identifiers import is_json_encodable_text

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


def _has_control_character(text: str) -> bool:
    """Return whether ``text`` contains a C0 control character or DEL."""
    return any(ord(character) < 0x20 or ord(character) == 0x7F for character in text)


def _route_provider_pid(provider_pid: str) -> str:
    """Return the provider process identifier a uniform process error may carry."""
    if provider_pid == "request" or _has_control_character(provider_pid) or not is_json_encodable_text(provider_pid):
        return ""
    return provider_pid


def process_error_document(kind: ProcessKind, reason: str, code: str, provider_pid: str = "") -> dict[str, JsonValue]:
    """Build a negotiation or transfer error document that carries only the route's provider segment.

    ``providerPid`` is the route's provider process segment, or ``""`` when it is
    absent, is ``request``, holds a control character or cannot be encoded;
    ``consumerPid`` is always ``""``.

    :param kind: Process area.
    :param reason: Safe human-readable failure reason.
    :param code: Machine-readable DSP error code.
    :param provider_pid: Provider process segment of the route, if any.
    :return: Fresh error document.
    """
    return error_document(kind, reason, code=code, provider_pid=_route_provider_pid(provider_pid), consumer_pid="")


def process_not_found(kind: ProcessKind, provider_pid: str = "") -> DspProtocolError:
    """Return the one uniform not-found error of a negotiation or transfer endpoint.

    The same error answers, for an authenticated party, an unknown process, a
    process owned by another party, an unknown or foreign agreement, and an
    unrouted path under a process area, so none of these cases can be told
    apart. It depends only on the area and the route's provider process segment.

    :param kind: Process area.
    :param provider_pid: Provider process segment of the route, if any.
    :return: 404 ``not-found`` error with fixed reason and an empty ``consumerPid``.
    """
    return DspProtocolError(
        kind,
        404,
        "not found",
        code="not-found",
        provider_pid=_route_provider_pid(provider_pid),
        consumer_pid="",
    )


def authentication_failed(
    kind: ProcessKind, provider_pid: str, *, status_code: int, code: str, reason: str
) -> DspProtocolError:
    """Return the error of a negotiation or transfer request that authenticates no party.

    Like :func:`process_not_found`, it depends only on the area, the route's
    provider process segment and the authenticator's answer, so it reveals
    nothing about whether the process exists.

    :param kind: Process area.
    :param provider_pid: Provider process segment of the route, if any.
    :param status_code: ``401``, or ``400`` for a malformed request.
    :param code: Authenticator's error code.
    :param reason: Authenticator's reason.
    :return: Error with an empty ``consumerPid``.
    """
    return DspProtocolError(
        kind,
        status_code,
        reason,
        code=code,
        provider_pid=_route_provider_pid(provider_pid),
        consumer_pid="",
    )


__all__ = [
    "DspRoute",
    "ProcessKind",
    "authentication_failed",
    "classify_route",
    "process_error_document",
    "process_not_found",
    "route_path",
]
