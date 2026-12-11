"""Checks for the anonymous-session tokens of ``httk.serve.http.sessions`` and their endpoint."""

import asyncio
import base64
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from starlette.testclient import TestClient

from httk.serve import ASGIAppMount, compose_asgi_apps
from httk.serve.http import (
    ANONYMOUS_SESSION_PROTOCOL,
    ANONYMOUS_SESSION_VERSION,
    AnonymousSessions,
    SessionChallenge,
    SessionIdentity,
    create_anonymous_session_app,
)

KEY = bytes(range(32))
START = datetime(2026, 12, 1, 12, 0, 0, 300000, tzinfo=UTC)


class Clock:
    """A settable aware clock."""

    def __init__(self, now: datetime = START) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _sessions(clock: Clock | None = None, **options: object) -> AnonymousSessions:
    return AnonymousSessions(key=KEY, clock=clock or Clock(), **options)  # type: ignore[arg-type]


def _decode(token: str) -> bytes:
    return base64.urlsafe_b64decode(token + "=")


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def test_issued_token_authenticates_to_its_session_identifier() -> None:
    sessions = _sessions()
    token = sessions.issue()
    assert len(token) == 75
    assert set(token) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    raw = _decode(token)
    assert len(raw) == 56
    identity = sessions.authenticate(f"Bearer {token}")
    assert identity is not None
    assert identity == SessionIdentity(
        f"urn:uuid:{UUID(bytes=raw[:16])}",
        datetime.fromtimestamp(int.from_bytes(raw[16:24], "big"), UTC),
    )
    assert identity.expires_at == datetime.fromtimestamp(int(START.timestamp()) + 1 + 86400, UTC)
    assert sessions.authenticate(f"bearer {token}") == identity
    assert sessions.authenticate(f"BEARER   {token}") == identity
    other = sessions.issue()
    assert sessions.authenticate(f"Bearer {other}") not in {None, identity}
    assert sessions.auth == {"protocol": ANONYMOUS_SESSION_PROTOCOL, "version": ANONYMOUS_SESSION_VERSION}
    assert ANONYMOUS_SESSION_PROTOCOL == "https://schemas.httk.org/protocols/anonymous-session"
    assert sessions.lifetime_seconds == 86400


def _flip(token: str, byte: int) -> str:
    raw = bytearray(_decode(token))
    raw[byte] ^= 0x01
    return _encode(bytes(raw))


def _rejected_values(token: str) -> list[object]:
    last = token[-1]
    # The final character carries two unused low bits; setting one is a non-canonical encoding.
    non_canonical = (
        token[:-1]
        + "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"[
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_".index(last) | 1
        ]
    )
    assert non_canonical != token and _decode(non_canonical) == _decode(token)
    return [
        None,
        "",
        b"Bearer " + token.encode(),
        token,
        f"Basic {token}",
        "Bearer",
        "Bearer ",
        f"Bearer{token}",
        f" Bearer {token}",
        f"Bearer {token} ",
        f"Bearer {token}\n",
        f"Bearer\t{token}",
        f"Bearer {token} {token}",
        f"Bearer {token}, Bearer {token}",
        f"Bearer {token}=",
        f"Bearer {non_canonical}",
        f"Bearer {token[:-1]}",
        f"Bearer {token}A",
        f"Bearer {token * 2}",
        f"Bearer {token[:-1]}é",
        f"Bearer {token[:-1]}+",
        f"Bearer {token[:-1]}/",
        f"Bearer {_flip(token, 0)}",
        f"Bearer {_flip(token, 20)}",
        f"Bearer {_flip(token, 55)}",
        f"Bearer {AnonymousSessions(key=bytes(32), clock=Clock()).issue()}",
    ]


def test_authenticate_rejects_everything_but_one_canonical_valid_token() -> None:
    sessions = _sessions()
    token = sessions.issue()
    for value in _rejected_values(token):
        assert sessions.authenticate(value) is None, value  # type: ignore[arg-type]


def _challenge(status: int, code: str, reason: str) -> SessionChallenge:
    return SessionChallenge(
        status,
        f'Bearer realm="https://schemas.httk.org/protocols/anonymous-session", error="{code}", error_description="{reason}"',
        code,
        reason,
    )


def test_challenge_follows_rfc6750_and_names_expiry_only_for_a_genuine_token() -> None:
    clock = Clock()
    sessions = _sessions(clock)
    token = sessions.issue()
    other = AnonymousSessions(key=bytes(range(1, 33)), clock=clock).issue()
    required = SessionChallenge(
        401,
        'Bearer realm="https://schemas.httk.org/protocols/anonymous-session"',
        "authentication-required",
        "authenticate with Authorization: Bearer <anonymous-session token>",
    )
    invalid = _challenge(401, "invalid_token", "the access token is not a valid anonymous-session token")
    empty = _challenge(400, "invalid_request", "the Bearer credential holds no token")
    duplicated = _challenge(400, "invalid_request", "send exactly one Authorization field")
    for authorizations, expected in (
        ((), required),
        (("",), required),
        ((token,), required),
        ((f"Basic {token}",), required),
        ((f"Bearerx {token}",), required),
        (("Bearer",), empty),
        (("Bearer ",), empty),
        (("bearer \t ",), empty),
        ((f"BEARER {token}x",), invalid),
        ((f"Bearer\t{token}",), invalid),
        ((f"Bearer {other}",), invalid),
        ((f"Bearer {token}é",), invalid),
        ((f"Bearer {token}", f"Bearer {token}"), duplicated),
        (("", ""), duplicated),
    ):
        assert sessions.challenge(authorizations) == expected, authorizations
    clock.now = sessions.authenticate(f"Bearer {token}").expires_at  # type: ignore[union-attr]
    assert sessions.challenge((f"Bearer {token}",)) == _challenge(
        401, "invalid_token", "the access token expired; obtain a new session"
    )
    assert sessions.challenge((f"Bearer {other}",)) == invalid


def test_expiry_is_at_least_the_advertised_lifetime_and_exclusive() -> None:
    clock = Clock()
    sessions = _sessions(clock, lifetime=timedelta(seconds=10))
    assert sessions.lifetime_seconds == 10
    token = sessions.issue()
    expiry = int.from_bytes(_decode(token)[16:24], "big")
    assert expiry == int(START.timestamp()) + 1 + 10
    clock.now = START + timedelta(seconds=10)
    assert sessions.authenticate(f"Bearer {token}") is not None
    clock.now = datetime.fromtimestamp(expiry, UTC) - timedelta(microseconds=1)
    assert sessions.authenticate(f"Bearer {token}") is not None
    clock.now = datetime.fromtimestamp(expiry, UTC)
    assert sessions.authenticate(f"Bearer {token}") is None
    clock.now = datetime.fromtimestamp(expiry + 1, UTC)
    assert sessions.authenticate(f"Bearer {token}") is None


@pytest.mark.parametrize(
    ("options", "error"),
    [
        ({"key": KEY[:31]}, ValueError),
        ({"key": b""}, ValueError),
        ({"key": "k" * 32}, TypeError),
        ({"lifetime": timedelta(0)}, ValueError),
        ({"lifetime": timedelta(seconds=-1)}, ValueError),
        ({"lifetime": timedelta(seconds=1, microseconds=500)}, ValueError),
        ({"lifetime": timedelta(milliseconds=500)}, ValueError),
        ({"lifetime": timedelta(days=366, seconds=1)}, ValueError),
        ({"lifetime": 3600}, TypeError),
        ({"clock": "now"}, TypeError),
    ],
)
def test_constructor_validates_key_lifetime_and_clock(options: dict[str, object], error: type[Exception]) -> None:
    with pytest.raises(error):
        AnonymousSessions(**options)  # type: ignore[arg-type]


def test_accepted_bounds_and_aware_clock() -> None:
    assert AnonymousSessions(lifetime=timedelta(seconds=1)).lifetime_seconds == 1
    assert AnonymousSessions(lifetime=timedelta(days=366)).lifetime_seconds == 366 * 86400
    assert AnonymousSessions(key=bytes(64)).authenticate(f"Bearer {AnonymousSessions(key=bytes(64)).issue()}")
    with pytest.raises(ValueError, match="aware"):
        AnonymousSessions(clock=lambda: START.replace(tzinfo=None))
    clock = Clock()
    turns_naive = AnonymousSessions(clock=clock)
    token = turns_naive.issue()
    clock.now = START.replace(tzinfo=None)
    with pytest.raises(ValueError, match="aware"):
        turns_naive.issue()
    with pytest.raises(ValueError, match="aware"):
        turns_naive.authenticate(f"Bearer {token}")
    # The default key is random per issuer, so tokens never cross issuers.
    assert AnonymousSessions().authenticate(f"Bearer {AnonymousSessions().issue()}") is None


def test_session_app_answers_unexpected_failures_with_a_json_internal_error() -> None:
    clock = Clock()
    app = create_anonymous_session_app(_sessions(clock))
    clock.now = START.replace(tzinfo=None)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post("/")
        assert response.status_code == 500
        assert response.headers["content-type"] == "application/json"
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {"error": "internal_error"}


def test_standalone_session_app_answers_any_path_and_rejects_other_issuers() -> None:
    sessions = _sessions()
    with TestClient(create_anonymous_session_app(sessions)) as client:
        response = client.post("/", content=b"ignored, not parsed")
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/json"
        assert response.headers["cache-control"] == "no-store"
        document = response.json()
        assert set(document) == {"access_token", "token_type", "expires_in"}
        assert document["token_type"] == "Bearer"
        assert document["expires_in"] == sessions.lifetime_seconds == 86400
        assert sessions.authenticate(f"Bearer {document['access_token']}") is not None
        for method in ("GET", "PUT", "DELETE"):
            refused = client.request(method, "/")
            assert refused.status_code == 405
            assert refused.headers["content-type"] == "application/json"
            assert refused.headers["allow"] == "POST"
            assert refused.headers["cache-control"] == "no-store"
            assert refused.json() == {"error": "method_not_allowed"}
        unrouted = client.post("/a%0Ab")
        assert unrouted.status_code == 404
        assert unrouted.headers["cache-control"] == "no-store"
        assert unrouted.headers["x-content-type-options"] == "nosniff"
        assert unrouted.json() == {"error": "not_found"}
        assert response.headers["x-content-type-options"] == "nosniff"
    with pytest.raises(TypeError):
        create_anonymous_session_app(object())  # type: ignore[arg-type]


@pytest.mark.parametrize("composed", [False, True])
def test_session_app_guards_control_chars_and_non_utf8_query(composed: bool) -> None:
    """Standalone and mounted in a composition, the endpoint answers in its own JSON error style."""
    sessions_app = create_anonymous_session_app(_sessions())
    app = compose_asgi_apps([ASGIAppMount("/session", sessions_app)]) if composed else sessions_app
    prefix = "/session" if composed else ""

    async def raw_post(
        path: str, *, root_path: str = "", query_string: bytes = b""
    ) -> tuple[int, dict[str, str], dict[str, str]]:
        path = prefix + path
        messages: list[dict[str, object]] = []

        async def receive() -> dict[str, object]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, object]) -> None:
            messages.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("latin-1"),
            "root_path": root_path,
            "query_string": query_string,
            "headers": [],
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 80),
            "state": {},
        }
        await app(scope, receive, send)
        start = next(message for message in messages if message["type"] == "http.response.start")
        headers = {
            name.decode("latin-1").lower(): value.decode("latin-1")
            for name, value in start["headers"]  # type: ignore[attr-defined]
        }
        body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")  # type: ignore[misc]
        return int(start["status"]), headers, json.loads(body)  # type: ignore[arg-type]

    for bad_path in ("/a\x00b", "/a\nb", "/a\rb", "/a\x7fb"):
        status, headers, payload = asyncio.run(raw_post(bad_path))
        assert (status, payload) == (404, {"error": "not_found"})
        assert headers["cache-control"] == "no-store"
        assert headers["x-content-type-options"] == "nosniff"

    status, headers, payload = asyncio.run(raw_post("/", root_path="/bad\x00root"))
    assert (status, payload) == (404, {"error": "not_found"})
    assert headers["x-content-type-options"] == "nosniff"

    status, headers, payload = asyncio.run(raw_post("/", query_string=b"a=\xff"))
    assert (status, payload) == (400, {"error": "invalid_request"})
    assert headers["cache-control"] == "no-store"
    assert headers["x-content-type-options"] == "nosniff"


def test_sessions_never_load_dsp() -> None:
    """The session service knows no protocol it authenticates for: importing it loads no DSP module."""
    script = "import sys, httk.serve.http.sessions; print(any(n.startswith('httk.serve.dsp') for n in sys.modules))"
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, check=True, text=True)
    assert result.stdout.strip() == "False"


def test_protocol_identifiers_are_httk_owned() -> None:
    sessions = _sessions()
    assert sessions.auth == {"protocol": ANONYMOUS_SESSION_PROTOCOL, "version": ANONYMOUS_SESSION_VERSION}
    assert ANONYMOUS_SESSION_PROTOCOL == "https://schemas.httk.org/protocols/anonymous-session"
    assert ANONYMOUS_SESSION_VERSION == "1"
    challenge = sessions.challenge([])
    assert challenge.www_authenticate == f'Bearer realm="{ANONYMOUS_SESSION_PROTOCOL}"'


def test_the_documented_example_runs() -> None:
    """The ``docs/http/sessions.md`` example is executed, not only rendered."""
    from pathlib import Path

    page = (Path(__file__).resolve().parents[1] / "docs" / "http" / "sessions.md").read_text(encoding="utf-8")
    [example] = [block.split("\n", 1)[1] for block in page.split("```")[1::2] if block.startswith("python\n")]
    result = subprocess.run([sys.executable, "-c", example], capture_output=True, check=True, text=True)
    assert result.stdout.strip() == "True True"
