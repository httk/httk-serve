"""The provider's own HTTPS-pull data plane for protected datasets.

A transfer of a protected dataset, whose distribution has no download URL,
starts with a data address carrying a per-transfer credential (endpoint
property ``authorization``, ``authType`` ``bearer``). This application serves
such a dataset's file to a request presenting that credential as
``Authorization: Bearer <credential>``, while the provider accepts it (see
:meth:`~httk.serve.dsp.provider.DspProvider.authorize_data_access`). It is not
a DSP endpoint: failures answer as an RFC 6750 protected resource.
"""

import asyncio
import logging
import re
import stat
from collections.abc import Mapping
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount
from starlette.types import Receive, Scope, Send

from httk.serve.http import ServeApp

from .config import _iana_media_type
from .errors import route_path
from .provider import DspProvider

_LOGGER = logging.getLogger(__name__)

DATA_PLANE_REALM = "https://schemas.httk.org/protocols/dsp-data-plane"
"""The ``realm`` of every data-plane challenge, distinct from any session realm."""

_CHALLENGE = f'Bearer realm="{DATA_PLANE_REALM}"'
_BEARER = re.compile(r"Bearer(?:[ \t]+(.*))?", re.IGNORECASE | re.ASCII | re.DOTALL)
_NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_INVALID_TOKEN = "the data credential does not grant this resource"


def _error(status_code: int, error: str, description: str, challenge: str | None = None) -> Response:
    headers = dict(_NO_STORE)
    if challenge is not None:
        headers["WWW-Authenticate"] = challenge
    return JSONResponse({"error": error, "error_description": description}, status_code=status_code, headers=headers)


def _rfc6750(status_code: int, error: str, description: str) -> Response:
    return _error(status_code, error, description, f'{_CHALLENGE}, error="{error}", error_description="{description}"')


class _DataPlane:
    """Answer every request below the mount point; see :func:`create_data_plane_app`."""

    def __init__(self, provider: DspProvider, files: Mapping[str, tuple[str, Path]]) -> None:
        self.provider = provider
        self.files = dict(files)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        # Whole files only: FileResponse would otherwise answer range requests.
        headers = [(name, value) for name, value in scope["headers"] if name.lower() not in (b"range", b"if-range")]
        scope = {**scope, "headers": headers}
        response = await self._respond(scope)
        await response(scope, receive, send)

    async def _respond(self, scope: Scope) -> Response:
        if scope["method"] not in ("GET", "HEAD"):
            response = _error(405, "method_not_allowed", "only GET and HEAD are supported")
            response.headers["Allow"] = "GET, HEAD"
            return response
        authorizations = [
            value.decode("latin-1") for name, value in scope["headers"] if name.lower() == b"authorization"
        ]
        if len(authorizations) > 1:
            return _rfc6750(400, "invalid_request", "send exactly one Authorization field")
        bearer = _BEARER.fullmatch(authorizations[0]) if authorizations else None
        if bearer is None:
            return _error(
                401,
                "authentication_required",
                "present the transfer's data credential as Authorization: Bearer <credential>",
                _CHALLENGE,
            )
        credential = (bearer.group(1) or "").strip(" \t")
        if not credential:
            return _rfc6750(400, "invalid_request", "the Bearer credential holds no token")
        entry = self.files.get(route_path(scope["path"], scope.get("root_path", "")))
        try:
            profile = await self.provider.authorize_data_access(credential, None if entry is None else entry[0])
        except Exception:
            _LOGGER.exception("authorizing a data-plane request failed")
            return _error(500, "server_error", "internal error")
        if profile is None or entry is None:
            return _rfc6750(401, "invalid_token", _INVALID_TOKEN)
        media_type = _iana_media_type(profile.distribution.media_type)
        if media_type is None:
            _LOGGER.error("a protected distribution has no IANA media-type IRI")
            return _error(500, "server_error", "internal error")
        try:
            stat_result = await asyncio.to_thread(entry[1].stat)
        except OSError:
            _LOGGER.exception("a protected dataset's file cannot be read")
            return _error(500, "server_error", "internal error")
        if not stat.S_ISREG(stat_result.st_mode):
            _LOGGER.error("a protected dataset's file is not a regular file")
            return _error(500, "server_error", "internal error")
        try:
            await asyncio.to_thread(lambda: entry[1].open("rb").close())
        except OSError:
            _LOGGER.exception("a protected dataset's file cannot be opened")
            return _error(500, "server_error", "internal error")
        # Limitation: whole files only, no Range support; large files would need it.
        response = FileResponse(entry[1], headers={**_NO_STORE, "Content-Type": media_type}, stat_result=stat_result)
        del response.headers["accept-ranges"]
        return response


async def _internal_error(_request: Request, _error_value: Exception) -> Response:
    return _error(500, "server_error", "internal error")


def create_data_plane_app(provider: DspProvider, files: Mapping[str, tuple[str, Path]]) -> ServeApp:
    """Create the data plane serving the files of ``provider``'s protected datasets.

    Requests are answered by exact path, relative to the mount point; there is
    no directory listing and no path resolution. Mount the application so that
    each protected distribution's ``access_url`` is its mount point followed
    by its path here. ``GET`` and ``HEAD`` need exactly one ``Authorization:
    Bearer <credential>`` that the provider accepts for the requested dataset
    (see :meth:`~httk.serve.dsp.provider.DspProvider.authorize_data_access`);
    the whole regular file is then served, ignoring ``Range``, with exactly the
    media type named by its distribution's IANA media-type IRI. A WebSocket connection is closed at once (code
    ``1008``); the application has no lifespan work. Every HTTP response
    carries ``Cache-Control: no-store``, and failures answer as an RFC 6750
    protected resource with a ``Bearer`` challenge whose realm is
    :data:`DATA_PLANE_REALM`:

    - other methods: ``405`` with ``Allow: GET, HEAD``, on every path, before
      any authentication;
    - no ``Authorization``, or another scheme: ``401``, no error code;
    - more than one ``Authorization``, or ``Bearer`` without a credential:
      ``400`` ``invalid_request``;
    - a credential the provider does not accept for the path, for any reason,
      including an unknown path: ``401`` ``invalid_token``, always the same
      answer, so that it reveals neither why nor which files exist;
    - a mapped file that is missing or not a regular file, or any other
      failure before the response starts: a JSON ``500``. A file that
      disappears or fails after the headers were sent ends the response early.

    :param provider: Provider, with an authenticator, whose transfers issue the credentials.
    :param files: Mount-relative request paths (such as ``/one.csv``), each
        mapped to the identifier of the dataset it belongs to and the file served.
    :return: Mountable serving application.
    :raises TypeError: If ``provider`` is not a :class:`~httk.serve.dsp.provider.DspProvider`
        or an entry of ``files`` is malformed.
    :raises ValueError: If ``provider`` has no authenticator, or a path is not
        a single absolute path below the mount point.
    """
    if not isinstance(provider, DspProvider):
        raise TypeError("provider must be a DspProvider")
    if provider.authenticator is None:
        raise ValueError("the data plane requires a provider with an authenticator")
    if not isinstance(files, Mapping):
        raise TypeError("files must map paths to (dataset identifier, file path) pairs")
    for path, entry in files.items():
        if (
            not isinstance(path, str)
            or not isinstance(entry, tuple)
            or len(entry) != 2
            or not isinstance(entry[0], str)
            or not isinstance(entry[1], Path)
        ):
            raise TypeError("files must map paths to (dataset identifier, file path) pairs")
        if not path.startswith("/") or path == "/":
            raise ValueError("data-plane paths must be absolute file paths below the mount point")
    return Starlette(routes=[Mount("", app=_DataPlane(provider, files))], exception_handlers={500: _internal_error})


__all__ = ["DATA_PLANE_REALM", "create_data_plane_app"]
