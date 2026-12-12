"""The request boundary of an application: control characters, request body size and disconnects.

:class:`RequestBoundary` is a pure ASGI middleware that bounds every HTTP
request before the application it wraps routes it.
:func:`~httk.serve.http.openapi.create_openapi_app` installs it around every
application it builds; other applications may install it themselves. Every
answer it gives itself is fixed server text, in the application's own error
format, or plain text for an application without one.
"""

import logging
from collections.abc import Callable

from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ._body import _BODY_TOO_LARGE, _CONTENT_LENGTH, BODY_LENGTH_INVALID
from ._routing import _CONTROL_CHARACTER

BODY_TOO_LARGE = _BODY_TOO_LARGE
"""The fixed reason of a ``413`` answer."""

_NOT_FOUND = "not found"

_PLAIN = {
    400: "Bad Request",
    404: "Not Found",
    413: "Content Too Large",
}
"""The fixed plain-text bodies of the boundary's answers without an error format."""

type BoundaryErrorResponse = Callable[[str, int, str], Response]
"""Build an application's answer to a request the boundary refuses.

Called with the request path relative to the application's mount point (to
select the answer's style only, never to be carried in it), the status
(``400``, ``404`` or ``413``) and a fixed reason text: :data:`BODY_LENGTH_INVALID`,
``"not found"`` or :data:`BODY_TOO_LARGE`.
"""

_LOGGER = logging.getLogger(__name__)


class _BodyTooLarge(Exception):
    """Abort the downstream application once the request body has exceeded the limit."""


def _route_path(path: str, root_path: str) -> str:
    """Return the request path relative to the application's mount point, as routing sees it.

    A trailing ``/`` of ``root_path`` is ignored: Starlette's ``Mount`` sets one
    when the path ends in a newline, which its ``$`` pattern anchor admits.
    """
    root_path = root_path.rstrip("/")
    if root_path and (path == root_path or path.startswith(root_path + "/")):
        return path[len(root_path) :]
    return path


class RequestBoundary:
    """Bound every HTTP request before the application it wraps sees it.

    - A decoded ``path`` or ``root_path`` holding a C0 control character
      (U+0000 to U+001F) or DEL answers ``404`` before routing. Starlette
      route patterns end in ``$``, which also matches before a final newline,
      so such paths could otherwise reach a route under a name that is not the
      route's.
    - A ``Content-Length`` must be one field of decimal digits only; anything
      else answers ``400``. A declared length over ``request_body_bytes``
      answers ``413`` before anything is read. Both apply to every request,
      whether or not the application would read its body.
    - The body is counted chunk by chunk as the application receives it, so a
      chunked body is bounded too: once the count exceeds
      ``request_body_bytes``, the application's next receive fails, everything
      it sends from then on is dropped (an inner ``500`` included), and the
      boundary answers ``413`` itself, unless a response had already started,
      in which case that response ends truncated.
    - Once the client has disconnected before the response is complete,
      nothing reaches it: everything the application sends from then on is
      dropped, and whatever it raises is dropped too, logged at ``DEBUG``
      only. A disconnect a server reports after the complete response, as
      uvicorn does to an application waiting for one, silences nothing.

    The boundary's own answers come from ``error_response``, or are fixed
    plain text without one. Nothing taken from the request is carried.
    WebSocket and lifespan scopes pass through unchanged.

    :param app: The application to bound.
    :param request_body_bytes: Largest accepted request body, in bytes (the
        ``request_body_bytes`` limit).
    :param error_response: Builds the application's own answer to a refused
        request (see :data:`BoundaryErrorResponse`).
    :raises TypeError: If ``request_body_bytes`` is not an ``int``, or
        ``error_response`` is given but not callable.
    :raises ValueError: If ``request_body_bytes`` is not positive.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        request_body_bytes: int,
        error_response: BoundaryErrorResponse | None = None,
    ) -> None:
        if type(request_body_bytes) is not int:
            raise TypeError("request_body_bytes must be an int")
        if request_body_bytes <= 0:
            raise ValueError("request_body_bytes must be positive")
        if error_response is not None and not callable(error_response):
            raise TypeError("error_response must be callable")
        self.app = app
        self.error_response = error_response
        self.request_body_bytes = request_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Bound one request, as described in the class docstring.

        :param scope: ASGI connection scope.
        :param receive: ASGI receive callable.
        :param send: ASGI send callable.
        """
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path")
        root_path = scope.get("root_path", "")
        if not isinstance(path, str) or not isinstance(root_path, str):
            await self._answer("", 404, _NOT_FOUND)(scope, receive, send)
            return
        # Captured now: routing below rewrites ``root_path`` in the shared scope.
        route_path = _route_path(path, root_path)
        if _CONTROL_CHARACTER.search(path) or _CONTROL_CHARACTER.search(root_path):
            await self._answer(route_path, 404, _NOT_FOUND)(scope, receive, send)
            return
        declared = [value for name, value in scope.get("headers", ()) if name.lower() == b"content-length"]
        if len(declared) > 1 or (declared and _CONTENT_LENGTH.fullmatch(declared[0].decode("latin-1")) is None):
            await self._answer(route_path, 400, BODY_LENGTH_INVALID)(scope, receive, send)
            return
        limit = self.request_body_bytes
        if declared and int(declared[0]) > limit:
            await self._answer(route_path, 413, BODY_TOO_LARGE)(scope, receive, send)
            return

        received = 0
        exceeded = False
        started = False
        completed = False
        disconnected = False

        async def counted_receive() -> Message:
            nonlocal received, exceeded, disconnected
            if exceeded:
                raise _BodyTooLarge
            message = await receive()
            # Once the response is complete, a server may report a disconnect that
            # is none; an application raising after that is not silenced.
            if message["type"] == "http.disconnect" and not completed:
                disconnected = True
            elif message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    exceeded = True
                    raise _BodyTooLarge
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal started, completed
            if exceeded or disconnected:
                return
            if message["type"] == "http.response.start":
                started = True
            elif message["type"] == "http.response.body" and not message.get("more_body", False):
                completed = True
            await send(message)

        try:
            await self.app(scope, counted_receive, guarded_send)
        except Exception:
            # Once the body is over the limit, whatever the application raised follows from it;
            # once the client is gone, nothing can reach it.
            if exceeded:
                pass
            elif disconnected:
                _LOGGER.debug("the client disconnected before the response", exc_info=True)
                return
            else:
                raise
        if exceeded and not started and not disconnected:
            await self._answer(route_path, 413, BODY_TOO_LARGE)(scope, receive, send)

    def _answer(self, path: str, status: int, reason: str) -> Response:
        """Build the boundary's own fixed answer, in the application's error format if it has one.

        ``path`` is the request path relative to the application's mount
        point; it selects the answer's style only and is never carried in it.
        """
        if self.error_response is not None:
            return self.error_response(path, status, reason)
        return PlainTextResponse(_PLAIN[status], status_code=status)


__all__ = ["BODY_LENGTH_INVALID", "BODY_TOO_LARGE", "BoundaryErrorResponse", "RequestBoundary"]
