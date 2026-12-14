"""The request boundary: control characters, Content-Length, body size and disconnects, on raw ASGI."""

import asyncio
import logging
from collections.abc import Sequence
from typing import Any

import pytest
from starlette.responses import PlainTextResponse, Response
from starlette.types import Message, Receive, Scope, Send

from httk.serve.http import BODY_LENGTH_INVALID, BODY_TOO_LARGE, RequestBoundary

LIMIT = 10


def _scope(method: str, path: str, headers: Sequence[tuple[str, str]] = (), root_path: str = "") -> Scope:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode("utf-8", "surrogateescape"),
        "root_path": root_path,
        "query_string": b"",
        "headers": [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in headers],
        "client": ("127.0.0.1", 50000),
        "server": ("provider.example", 443),
    }


def _drive(app: Any, scope: Scope, chunks: Sequence[bytes] = (b"",), *, readable: bool = True) -> list[Message]:
    """Call ``app`` once with a body in ``chunks`` and return every message it sent; a disconnect follows the body.

    With ``readable`` false, any attempt to read the body fails the test.
    """
    pending: list[Message] = [
        {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
        for index, chunk in enumerate(chunks)
    ]
    sent: list[Message] = []

    async def receive() -> Message:
        assert readable, "the body must not be read"
        return pending.pop(0) if pending else {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    return sent


def _response(sent: list[Message]) -> tuple[int, bytes]:
    """Return the one response the messages hold: status and body."""
    starts = [message for message in sent if message["type"] == "http.response.start"]
    assert len(starts) == 1, sent
    return starts[0]["status"], b"".join(
        message.get("body", b"") for message in sent if message["type"] == "http.response.body"
    )


async def _reading(scope: Scope, receive: Receive, send: Send) -> None:
    """Read the whole body, then answer ``200`` with the number of bytes read."""
    size = 0
    while True:
        message = await receive()
        size += len(message.get("body", b""))
        if not message.get("more_body"):
            break
    await PlainTextResponse(str(size))(scope, receive, send)


async def _ignoring(scope: Scope, receive: Receive, send: Send) -> None:
    """Answer ``200`` without reading the body."""
    await PlainTextResponse("ok")(scope, receive, send)


def test_a_body_within_the_limit_passes_and_one_byte_more_answers_413() -> None:
    boundary = RequestBoundary(_reading, request_body_bytes=LIMIT)
    assert _response(_drive(boundary, _scope("POST", "/x"), [b"12345", b"67890"])) == (200, b"10")
    assert _response(_drive(boundary, _scope("POST", "/x"), [b"12345", b"678901"])) == (413, b"Content Too Large")


def test_a_declared_length_over_the_limit_answers_413_unread_even_where_nothing_reads_the_body() -> None:
    boundary = RequestBoundary(_ignoring, request_body_bytes=LIMIT)
    declared = _scope("POST", "/x", [("Content-Length", str(LIMIT + 1))])
    assert _response(_drive(boundary, declared, readable=False)) == (413, b"Content Too Large")
    within = _scope("POST", "/x", [("Content-Length", str(LIMIT))])
    assert _response(_drive(boundary, within, readable=False)) == (200, b"ok")


@pytest.mark.parametrize("value", ["", " 1", "1 ", "+1", "-1", "1e1", "0x1", "1,1", "١", "1" * 21])
def test_a_malformed_content_length_answers_400_unread(value: str) -> None:
    boundary = RequestBoundary(_ignoring, request_body_bytes=LIMIT)
    scope = _scope("POST", "/x", [("Content-Length", value)] if value.isascii() else [])
    if not value.isascii():
        scope["headers"] = [(b"content-length", value.encode("utf-8"))]
    assert _response(_drive(boundary, scope, readable=False)) == (400, b"Bad Request")


def test_two_content_length_fields_answer_400() -> None:
    boundary = RequestBoundary(_ignoring, request_body_bytes=LIMIT)
    scope = _scope("POST", "/x", [("Content-Length", "1"), ("Content-Length", "1")])
    assert _response(_drive(boundary, scope, readable=False)) == (400, b"Bad Request")


@pytest.mark.parametrize(("path", "root_path"), [("/a\nb", ""), ("/a\x7f", ""), ("/r\n/a", "/r\n")])
def test_a_control_character_in_the_path_or_root_path_answers_404_before_the_application(
    path: str, root_path: str
) -> None:
    async def unreachable(scope: Scope, receive: Receive, send: Send) -> None:
        raise AssertionError("the application must not be reached")

    boundary = RequestBoundary(unreachable, request_body_bytes=LIMIT)
    assert _response(_drive(boundary, _scope("GET", path, root_path=root_path), readable=False)) == (
        404,
        b"Not Found",
    )


def test_the_boundary_drops_what_the_application_sends_after_the_limit() -> None:
    async def swallowing(scope: Scope, receive: Receive, send: Send) -> None:
        try:
            while (await receive()).get("more_body"):
                pass
        except Exception:
            await send({"type": "http.response.start", "status": 500, "headers": []})
            await send({"type": "http.response.body", "body": b"inner failure"})
            return
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    boundary = RequestBoundary(swallowing, request_body_bytes=LIMIT)
    assert _response(_drive(boundary, _scope("POST", "/x"), [b"12345", b"67890"])) == (200, b"ok")
    assert _response(_drive(boundary, _scope("POST", "/x"), [b"12345", b"678901"])) == (413, b"Content Too Large")

    async def started(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await receive()
        await receive()

    # A response that had already started is not replaced.
    sent = _drive(RequestBoundary(started, request_body_bytes=3), _scope("POST", "/x"), [b"12", b"34"])
    assert [message["type"] for message in sent] == ["http.response.start"]


def test_a_client_that_disconnects_mid_body_gets_nothing_and_raises_nothing(caplog: pytest.LogCaptureFixture) -> None:
    async def failing_after_disconnect(scope: Scope, receive: Receive, send: Send) -> None:
        while (await receive())["type"] != "http.disconnect":
            pass
        await send({"type": "http.response.start", "status": 400, "headers": []})
        raise RuntimeError("follows from the disconnect")

    boundary = RequestBoundary(failing_after_disconnect, request_body_bytes=LIMIT)
    with caplog.at_level(logging.DEBUG):
        sent = _drive(boundary, _scope("POST", "/x", [("Transfer-Encoding", "chunked")]), [b"12"])
    assert sent == []
    assert [record for record in caplog.records if record.levelno > logging.DEBUG] == []


def test_a_disconnect_reported_after_the_complete_response_silences_nothing() -> None:
    """Once the response is complete, a server's ``http.disconnect`` is no client disconnect."""

    async def failing_after_response(scope: Scope, receive: Receive, send: Send) -> None:
        await PlainTextResponse("done")(scope, receive, send)
        await receive()
        await receive()
        raise RuntimeError("after the response")

    with pytest.raises(RuntimeError, match="after the response"):
        _drive(RequestBoundary(failing_after_response, request_body_bytes=LIMIT), _scope("GET", "/x"))


@pytest.mark.parametrize("root_path", ["/api", "/api/"])
def test_a_trailing_slash_of_the_root_path_is_ignored(root_path: str) -> None:
    seen: list[str] = []

    def recorded(path: str, status: int, reason: str) -> Response:
        seen.append(path)
        return PlainTextResponse("own", status_code=status)

    boundary = RequestBoundary(_ignoring, request_body_bytes=LIMIT, error_response=recorded)
    _drive(boundary, _scope("GET", "/api/x\n", root_path=root_path), readable=False)
    assert seen == ["/x\n"]


def test_an_unrelated_failure_still_propagates() -> None:
    async def failing(scope: Scope, receive: Receive, send: Send) -> None:
        await receive()
        raise RuntimeError("unrelated")

    with pytest.raises(RuntimeError, match="unrelated"):
        _drive(RequestBoundary(failing, request_body_bytes=LIMIT), _scope("POST", "/x"), [b"1", b"2"])


def test_an_error_format_gets_the_mount_relative_path_status_and_fixed_reason() -> None:
    seen: list[tuple[str, int, str]] = []

    def recorded(path: str, status: int, reason: str) -> Response:
        seen.append((path, status, reason))
        return PlainTextResponse("own", status_code=status)

    boundary = RequestBoundary(_reading, request_body_bytes=3, error_response=recorded)
    mounted = _scope("POST", "/api/a\nb", root_path="/api")
    assert _response(_drive(boundary, mounted, readable=False)) == (404, b"own")
    assert _response(_drive(boundary, _scope("POST", "/api/x", root_path="/api"), [b"12", b"34"])) == (413, b"own")
    malformed = _scope("POST", "/api/x", [("Content-Length", "x")], root_path="/api")
    assert _response(_drive(boundary, malformed, readable=False)) == (400, b"own")
    assert seen == [
        ("/a\nb", 404, "not found"),
        ("/x", 413, BODY_TOO_LARGE),
        ("/x", 400, BODY_LENGTH_INVALID),
    ]


def test_websocket_and_lifespan_scopes_pass_through() -> None:
    reached: list[str] = []

    async def recording(scope: Scope, receive: Receive, send: Send) -> None:
        reached.append(scope["type"])

    boundary = RequestBoundary(recording, request_body_bytes=LIMIT)
    for kind in ("websocket", "lifespan"):
        asyncio.run(boundary({"type": kind, "path": "/a\nb"}, _ignoring, _ignoring))  # type: ignore[arg-type]
    assert reached == ["websocket", "lifespan"]


@pytest.mark.parametrize(
    ("options", "error"),
    [
        ({"request_body_bytes": True}, TypeError),
        ({"request_body_bytes": 1.0}, TypeError),
        ({"request_body_bytes": 0}, ValueError),
        ({"request_body_bytes": 1, "error_response": "not callable"}, TypeError),
    ],
)
def test_the_boundary_refuses_malformed_settings(options: dict[str, Any], error: type[Exception]) -> None:
    with pytest.raises(error):
        RequestBoundary(_ignoring, **options)
