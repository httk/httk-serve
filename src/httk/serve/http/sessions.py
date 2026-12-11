"""Anonymous sessions: stateless bearer tokens for parties with no prior relationship.

A client obtains a token with ``POST`` at the session endpoint and presents it
as ``Authorization: Bearer <token>``. The token, authenticated by HMAC-SHA256,
proves continuity of one anonymous session and nothing else: whoever holds it
is that session. This module knows nothing about any protocol it authenticates
for; a DSP provider, for example, consumes it only through the structural
authenticator interface it expects.
"""

import base64
import binascii
import hashlib
import hmac
import math
import re
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from ._routing import _CONTROL_CHARACTER, _is_utf8
from .apptypes import ServeApp

ANONYMOUS_SESSION_PROTOCOL = "https://schemas.httk.org/protocols/anonymous-session"
"""Protocol identifier, advertised for example in a DSP version-discovery ``auth`` object."""

ANONYMOUS_SESSION_VERSION = "1"
"""Version of the anonymous-session protocol advertised next to its identifier."""

_DOMAIN = b"httk-anonymous-session/1\x00"
"""Domain-separation prefix of every MAC input."""

_SESSION_BYTES = 16
_EXPIRY_BYTES = 8
_PAYLOAD_BYTES = _SESSION_BYTES + _EXPIRY_BYTES
_TOKEN_BYTES = _PAYLOAD_BYTES + hashlib.sha256().digest_size
_TOKEN_CHARACTERS = math.ceil(_TOKEN_BYTES * 4 / 3)
"""Length of the unpadded base64url token: 56 bytes encode to 75 characters."""

_MINIMUM_KEY_BYTES = 32
_MAXIMUM_LIFETIME = timedelta(days=366)

_AUTHORIZATION = re.compile(rf"Bearer +([A-Za-z0-9_-]{{{_TOKEN_CHARACTERS}}})", re.IGNORECASE | re.ASCII)
"""An ``Authorization`` value holding one bearer token, the scheme matched case-insensitively."""

_BEARER_SCHEME = re.compile(r"Bearer(?:[ \t]+(.*))?", re.IGNORECASE | re.ASCII | re.DOTALL)
"""An ``Authorization`` value using the ``Bearer`` scheme, capturing what follows it."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class SessionIdentity:
    """The anonymous session an accepted token belongs to.

    :param party: ``urn:uuid:`` identifier of the session.
    :param expires_at: Aware UTC time from which the session's token is no
        longer accepted.
    """

    party: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class SessionChallenge:
    """The RFC 6750 answer to a request whose authorization is not a valid session token.

    :param status_code: ``401``, or ``400`` when the request is malformed.
    :param www_authenticate: ``WWW-Authenticate`` field value, a ``Bearer`` challenge.
    :param code: The RFC 6750 error code, or ``authentication-required`` when
        the request carries no ``Bearer`` credential at all.
    :param reason: Human-readable explanation.
    """

    status_code: int
    www_authenticate: str
    code: str
    reason: str


_CHALLENGE = f'Bearer realm="{ANONYMOUS_SESSION_PROTOCOL}"'
"""The ``Bearer`` challenge with its one ``realm`` auth-param, which RFC 6750 requires; the realm is the protocol."""

_REQUIRED = SessionChallenge(
    401,
    _CHALLENGE,
    "authentication-required",
    "authenticate with Authorization: Bearer <anonymous-session token>",
)


def _challenge(status_code: int, code: str, reason: str) -> SessionChallenge:
    return SessionChallenge(status_code, f'{_CHALLENGE}, error="{code}", error_description="{reason}"', code, reason)


class AnonymousSessions:
    """Issue and authenticate anonymous-session bearer tokens without stored state.

    A token carries a random session identifier and an expiry time, authenticated
    with HMAC-SHA256 under a server key. Nothing is stored: there is no session
    table, revocation or renewal, and a token stays valid until it expires. Holding
    a token is being that session; the session identifies a party only by its
    continuity, not by any external identity.

    :param key: HMAC key of at least 32 bytes. By default a random key is drawn
        for this object, so tokens do not survive a restart.
    :param lifetime: Token lifetime in whole seconds, from 1 second to 366 days.
    :param clock: Optional source of the current time, returning an aware
        datetime. It is called once here to check that it does.
    :raises TypeError: If ``key`` is not bytes, ``lifetime`` is not a timedelta, or
        ``clock`` is not callable.
    :raises ValueError: If ``key`` is shorter than 32 bytes, ``lifetime`` is out
        of range or not a whole number of seconds, or ``clock`` does not return an
        aware datetime.
    """

    def __init__(
        self,
        *,
        key: bytes | None = None,
        lifetime: timedelta = timedelta(hours=24),
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if key is None:
            key = secrets.token_bytes(_MINIMUM_KEY_BYTES)
        elif not isinstance(key, bytes):
            raise TypeError("key must be bytes")
        elif len(key) < _MINIMUM_KEY_BYTES:
            raise ValueError(f"key must hold at least {_MINIMUM_KEY_BYTES} bytes")
        if not isinstance(lifetime, timedelta):
            raise TypeError("lifetime must be a timedelta")
        if not timedelta(seconds=1) <= lifetime <= _MAXIMUM_LIFETIME or lifetime.microseconds != 0:
            raise ValueError("lifetime must be a whole number of seconds from 1 second to 366 days")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        self._key = key
        self._lifetime_seconds = lifetime.days * 86400 + lifetime.seconds
        self._clock = clock if clock is not None else _utc_now
        self._now()

    @property
    def auth(self) -> dict[str, str]:
        """Return the ``auth`` object naming this protocol, as a DSP version-discovery entry carries it."""
        return {"protocol": ANONYMOUS_SESSION_PROTOCOL, "version": ANONYMOUS_SESSION_VERSION}

    @property
    def clock(self) -> Callable[[], datetime]:
        """Return the source of the current time that tokens are issued and checked against."""
        return self._clock

    @property
    def lifetime_seconds(self) -> int:
        """Return the token lifetime in seconds, the ``expires_in`` of an issued token."""
        return self._lifetime_seconds

    def issue(self) -> str:
        """Issue a token for a new anonymous session.

        The token stays valid for at least :attr:`lifetime_seconds` from now.

        :return: Opaque bearer token.
        :raises ValueError: If the clock does not return an aware datetime.
        """
        expiry = math.ceil(self._now()) + self._lifetime_seconds
        payload = uuid4().bytes + expiry.to_bytes(_EXPIRY_BYTES, "big")
        token = base64.urlsafe_b64encode(payload + self._mac(payload)).rstrip(b"=")
        return token.decode("ascii")

    def authenticate(self, authorization: str | None) -> SessionIdentity | None:
        """Return the session of an ``Authorization`` value.

        The value must be exactly the ``Bearer`` scheme (case-insensitive), one or
        more spaces, and one unexpired token issued under this key in its canonical
        unpadded base64url form. Anything else, including a missing value, yields
        ``None``; attacker-supplied input never raises, only a misbehaving clock.

        :param authorization: ``Authorization`` header value, or ``None`` when absent.
        :return: The token's session, or ``None``.
        :raises ValueError: If the clock does not return an aware datetime.
        """
        signed = self._signed(authorization)
        if signed is None:
            return None
        session, expiry = signed
        if not self._now() < expiry:
            return None
        return SessionIdentity(f"urn:uuid:{session}", datetime.fromtimestamp(expiry, UTC))

    def challenge(self, authorizations: Sequence[str]) -> SessionChallenge:
        """Return the RFC 6750 answer to ``Authorization`` values that authenticate no session.

        Every challenge is ``Bearer`` with this protocol as its ``realm``. With no
        value, or one of another scheme, it carries no error code (RFC 6750,
        Section 3.1). More than one value, or a ``Bearer`` value without a token,
        is an ``invalid_request`` (``400``); any other bearer value that is not a
        token issued under this key, or one that has expired, is an
        ``invalid_token`` (``401``), the expiry named only for a token whose MAC
        verifies. The answer never depends on what the request addresses.

        :param authorizations: Every ``Authorization`` value of the request.
        :return: Status, ``WWW-Authenticate`` value, code and reason to answer with.
        :raises ValueError: If the clock does not return an aware datetime.
        """
        if len(authorizations) > 1:
            return _challenge(400, "invalid_request", "send exactly one Authorization field")
        bearer = _BEARER_SCHEME.fullmatch(authorizations[0]) if authorizations else None
        if bearer is None:
            return _REQUIRED
        if not (bearer.group(1) or "").strip(" \t"):
            return _challenge(400, "invalid_request", "the Bearer credential holds no token")
        signed = self._signed(authorizations[0])
        if signed is not None and not self._now() < signed[1]:
            return _challenge(401, "invalid_token", "the access token expired; obtain a new session")
        return _challenge(401, "invalid_token", "the access token is not a valid anonymous-session token")

    def _signed(self, authorization: str | None) -> tuple[UUID, int] | None:
        """Return the session and expiry of a bearer value whose token MAC verifies, expired or not."""
        if not isinstance(authorization, str) or not authorization.isascii():
            return None
        match = _AUTHORIZATION.fullmatch(authorization)
        if match is None:
            return None
        token = match.group(1)
        try:
            raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        except (binascii.Error, ValueError):
            return None
        if len(raw) != _TOKEN_BYTES or base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != token:
            return None
        payload, mac = raw[:_PAYLOAD_BYTES], raw[_PAYLOAD_BYTES:]
        if not hmac.compare_digest(mac, self._mac(payload)):
            return None
        return UUID(bytes=payload[:_SESSION_BYTES]), int.from_bytes(payload[_SESSION_BYTES:], "big")

    def _mac(self, payload: bytes) -> bytes:
        """Authenticate one token payload under the server key."""
        return hmac.new(self._key, _DOMAIN + payload, hashlib.sha256).digest()

    def _now(self) -> float:
        """Return the current Unix time from the configured clock."""
        now = self._clock()
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise ValueError("clock must return an aware datetime")
        return now.timestamp()


_NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


class _RejectSessionControlCharacters:
    """Reject control characters in ``path``/``root_path`` and non-UTF-8 queries in session JSON format."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = scope.get("path", "")
            root_path = scope.get("root_path", "")
            if (
                not isinstance(path, str)
                or not isinstance(root_path, str)
                or _CONTROL_CHARACTER.search(path)
                or _CONTROL_CHARACTER.search(root_path)
            ):
                await JSONResponse({"error": "not_found"}, status_code=404, headers=_NO_STORE)(scope, receive, send)
                return
            if not _is_utf8(scope.get("query_string", b"")):
                await JSONResponse({"error": "invalid_request"}, status_code=400, headers=_NO_STORE)(
                    scope, receive, send
                )
                return
        await self.app(scope, receive, send)


def create_anonymous_session_app(sessions: AnonymousSessions) -> ServeApp:
    """Create the application that issues anonymous-session tokens.

    ``POST`` returns ``200`` with ``{"access_token", "token_type": "Bearer",
    "expires_in"}`` as ``application/json``; the request body is ignored. The
    field names are those of an OAuth 2.0 token response, but this is not an
    OAuth 2.0 token endpoint. Any other method answers ``405`` with ``Allow:
    POST``, an unexpected failure ``500`` with no detail. Every response carries
    ``Cache-Control: no-store``, and every error a JSON ``{"error"}`` object.

    The application answers at whatever path it receives, so the caller places it
    at exactly one path, for example as the endpoint of an exact-path Starlette
    ``Route``.

    :param sessions: Token issuer whose tokens are handed out.
    :return: Application serving the token endpoint.
    :raises TypeError: If ``sessions`` is not :class:`AnonymousSessions`.
    """
    if not isinstance(sessions, AnonymousSessions):
        raise TypeError("sessions must be AnonymousSessions")

    async def issue(_request: Request) -> Response:
        document = {
            "access_token": sessions.issue(),
            "token_type": "Bearer",
            "expires_in": sessions.lifetime_seconds,
        }
        return JSONResponse(document, headers=_NO_STORE)

    async def internal_error(_request: Request, _error: Exception) -> Response:
        return JSONResponse({"error": "internal_error"}, status_code=500, headers=_NO_STORE)

    async def not_found(_request: Request, _error: Exception) -> Response:
        # Reachable on its own: the route's ".*" does not match a decoded newline.
        return JSONResponse({"error": "not_found"}, status_code=404, headers=_NO_STORE)

    async def method_not_allowed(_request: Request, error: Exception) -> Response:
        headers = dict(error.headers or {}) if isinstance(error, HTTPException) else {}
        return JSONResponse(
            {"error": "method_not_allowed"},
            status_code=405,
            headers={**headers, "Allow": "POST", **_NO_STORE},
        )

    app = Starlette(
        routes=[Route("/{path:path}", issue, methods=["POST"])],
        exception_handlers={404: not_found, 405: method_not_allowed, Exception: internal_error},
    )
    app.router.redirect_slashes = False
    app.add_middleware(_RejectSessionControlCharacters)
    return app


__all__ = [
    "ANONYMOUS_SESSION_PROTOCOL",
    "ANONYMOUS_SESSION_VERSION",
    "AnonymousSessions",
    "SessionChallenge",
    "SessionIdentity",
    "create_anonymous_session_app",
]
