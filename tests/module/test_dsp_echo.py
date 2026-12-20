"""No DSP, session or data-plane response carries a value taken from the request.

The search is that of ``test_http_echo``: distinct alphanumeric markers in the
route, query, headers and body, a required status for every request, and a
case-insensitive search of every header and the body for each marker, its
random suffix, and their percent-encoded and ``\\uXXXX``-escaped forms.

The single, protocol-required exception is asserted explicitly: the
``consumerPid`` a party chose for its own process appears in that party's own
process documents, success and error, and nowhere else. It never appears in a
response to another party, nor in one to a request that failed before the
party's own process was resolved.
"""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient
from test_dsp_data_plane import DATA_PATH, DataHarness
from test_dsp_sessions import CALLBACK, JSON_FORMAT, OFFER, ONE, _bearer, _message
from test_http_echo import _echoed, _encoded, _Markers, _Seen

from httk.serve.dsp import JsonValue


def _expect(
    client: TestClient,
    markers: _Markers,
    status: int,
    method: str,
    url: str,
    *,
    own: str | None = None,
    own_shown: bool = False,
    **kwargs: Any,
) -> _Seen:
    """Send one request, require its status, and require that no issued marker comes back.

    ``own`` is a party's own ``consumerPid`` marker, which must appear exactly when ``own_shown``.
    """
    response = client.request(method, url, **kwargs)
    assert response.status_code == status, (method, url, response.status_code, response.text)
    seen = _Seen.of(response)
    for marker in markers.issued:
        assert not _echoed(seen, marker), (method, url, marker, seen)
    markers.issued.clear()
    if own is not None:
        assert _echoed(seen, own) is own_shown, (method, url, own, own_shown, seen)
    return seen


@pytest.fixture
def harness(tmp_path: Path):
    with DataHarness(directory=tmp_path) as value:
        yield value


def test_the_owners_own_consumer_pid_is_found_in_its_own_documents(harness: DataHarness) -> None:
    """Positive control through the real DSP path: the search finds the one value DSP requires to be returned."""
    m = _Markers()
    token = harness.token()
    own = m("ownpid")
    m.issued.clear()
    pid = harness.negotiate(token, own)
    response = harness.client.get(f"/dsp/2025-1/negotiations/{pid}", headers=_bearer(token))
    assert response.status_code == 200
    assert _echoed(_Seen.of(response), own)
    assert not _echoed(_Seen.of(response), m("absent"))


def test_catalogue_and_session_responses_never_echo_the_request(harness: DataHarness) -> None:
    m = _Markers()
    c = harness.client
    catalogue = "/dsp/2025-1/catalog/request"
    _expect(c, m, 404, "GET", f"/dsp/{m('path')}")
    _expect(c, m, 404, "GET", f"/dsp/2025-1/{_encoded(m('pathenc'))}")
    _expect(c, m, 404, "GET", f"/dsp/2025-1/catalog/{m('nested')}%0A")
    _expect(c, m, 404, "POST", f"{catalogue}/", headers={"Host": f"{m('host')}.example"})
    _expect(c, m, 405, "GET", f"{catalogue}?{m('qname')}={m('qvalue')}")
    _expect(c, m, 200, "GET", f"/dsp/.well-known/dspace-version?{m('qname')}={m('qvalue')}")
    # Catalogue requests: filter, unknown members, page references and content negotiation.
    _expect(c, m, 400, "POST", catalogue, json=_message("CatalogRequestMessage", filter=[m("filter")]))
    _expect(c, m, 400, "POST", catalogue, json=_message("CatalogRequestMessage", filter=m("filterstring")))
    # Members the protocol ignores are accepted, and never returned.
    _expect(c, m, 200, "POST", catalogue, json={**_message("CatalogRequestMessage"), m("unknownkey"): m("unknown")})
    _expect(c, m, 400, "POST", catalogue, json={**_message(m("type"))})
    _expect(c, m, 400, "POST", catalogue, json=[m("array")])
    _expect(c, m, 400, "POST", catalogue, content=f'{{"{m("truncated")}":'.encode())
    _expect(
        c,
        m,
        404,
        "POST",
        f"{catalogue}?page={m('page')}&snapshot={m('snapshot')}",
        json=_message("CatalogRequestMessage"),
    )
    _expect(c, m, 404, "POST", f"{catalogue}?page=0&snapshot={m('snapshot')}", json=_message("CatalogRequestMessage"))
    _expect(
        c, m, 406, "POST", catalogue, json=_message("CatalogRequestMessage"), headers={"Accept": f"text/{m('accept')}"}
    )
    _expect(
        c,
        m,
        200,
        "POST",
        f"{catalogue}?{m('qname')}={m('qvalue')}",
        json=_message("CatalogRequestMessage"),
        headers={
            "Host": f"{m('host')}.example",
            "Authorization": f"Bearer {m('authorization')}",
            "If-None-Match": f'"{m("etag")}"',
            "Accept": f"application/json, application/{m('acceptother')};q=0.5",
        },
    )
    # The dataset route: an unknown, an encoded and a valid identifier.
    datasets = "/dsp/2025-1/catalog/datasets"
    _expect(c, m, 404, "GET", f"{datasets}/{m('dataset')}")
    _expect(c, m, 404, "GET", f"{datasets}/https%3A%2F%2Fprovider.example%2Fdatasets%2F{m('datasetenc')}")
    _expect(c, m, 404, "GET", f"{datasets}/{_encoded(m('datasetall'))}")
    _expect(c, m, 405, "POST", f"{datasets}/{m('dataset')}", json={m("body"): 1})
    _expect(c, m, 200, "GET", f"{datasets}/{ONE.dataset.id}?{m('qname')}={m('qvalue')}")
    # The session endpoint.
    _expect(
        c,
        m,
        200,
        "POST",
        f"/dsp/session?{m('qname')}={m('qvalue')}",
        json={m("sessionkey"): m("sessionvalue")},
        headers={"Authorization": f"Bearer {m('authorization')}", "Host": f"{m('host')}.example"},
    )
    _expect(c, m, 405, "GET", f"/dsp/session?{m('qname')}={m('qvalue')}")
    _expect(c, m, 404, "POST", f"/dsp/session/{m('sessionpath')}")


def test_process_responses_never_echo_the_request_but_the_owners_own_consumer_pid(harness: DataHarness) -> None:
    m = _Markers()
    c = harness.client
    owner, other = harness.token(), harness.token()
    own_header, other_header = _bearer(owner), _bearer(other)
    negotiations = "/dsp/2025-1/negotiations"
    transfers = "/dsp/2025-1/transfers"

    def request(**members: JsonValue) -> dict[str, JsonValue]:
        return _message(
            "ContractRequestMessage", **{"consumerPid": "c1", "callbackAddress": CALLBACK, "offer": OFFER, **members}
        )

    # Authentication failures, before anything is looked up.
    _expect(c, m, 401, "GET", f"{negotiations}/{m('unknown')}")
    _expect(c, m, 401, "GET", f"{negotiations}/{m('unknown')}", headers={"Authorization": f"Bearer {m('forged')}"})
    _expect(c, m, 401, "GET", f"{transfers}/{m('unknown')}", headers={"Authorization": f"{m('scheme')} {m('cred')}"})
    _expect(c, m, 400, "GET", f"{transfers}/{m('unknown')}", headers={"Authorization": "Bearer "})
    _expect(
        c,
        m,
        400,
        "GET",
        f"{negotiations}/{m('unknown')}",
        headers=[("Authorization", f"Bearer {m('one')}"), ("Authorization", f"Bearer {m('two')}")],
    )
    _expect(c, m, 401, "POST", f"{negotiations}/request", json=request(consumerPid=m("unauthpid")))
    # Creation requests that fail before any process of the party exists.
    own = m("ownpid")
    m.issued.clear()
    _expect(
        c,
        m,
        400,
        "POST",
        f"{negotiations}/request",
        json=request(consumerPid=own, offer={**OFFER, "@id": m("offerid")}),
        headers=own_header,
        own=own,
    )
    _expect(
        c,
        m,
        400,
        "POST",
        f"{negotiations}/request",
        json=request(consumerPid=own, offer={**OFFER, m("offerkey"): m("offervalue")}),
        headers=own_header,
        own=own,
    )
    _expect(
        c,
        m,
        400,
        "POST",
        f"{negotiations}/request",
        json=request(consumerPid=own, offer={**OFFER, "target": m("target")}),
        headers=own_header,
        own=own,
    )
    _expect(
        c,
        m,
        400,
        "POST",
        f"{negotiations}/request",
        json=request(consumerPid=own, callbackAddress=f"http://{m('callback')}.example/"),
        headers=own_header,
        own=own,
    )
    _expect(
        c,
        m,
        400,
        "POST",
        f"{negotiations}/request",
        json=request(consumerPid=own, callbackAddress=f"https://{m('callbackq')}.example/?{m('q')}"),
        headers=own_header,
        own=own,
    )
    _expect(
        c, m, 400, "POST", f"{negotiations}/request", json=request(consumerPid=f"{m('spaced')} x"), headers=own_header
    )
    _expect(
        c,
        m,
        400,
        "POST",
        f"{negotiations}/request",
        json=request(consumerPid=own, providerPid=m("initialpid")),
        headers=own_header,
        own=own,
    )
    _expect(
        c,
        m,
        400,
        "POST",
        f"{negotiations}/request",
        json={**request(consumerPid=own), "@type": m("type")},
        headers=own_header,
        own=own,
    )
    # The owner's negotiation: its own consumerPid is returned; its callback address and
    # members the protocol ignores never are.
    callback_host = m("callbackhost")
    seen = _expect(
        c,
        m,
        201,
        "POST",
        f"{negotiations}/request?{m('qname')}={m('qvalue')}",
        json={
            **request(consumerPid=own, callbackAddress=f"https://{callback_host}.example/{m('callbackpath')}"),
            m("unknownkey"): m("unknown"),
        },
        headers={**own_header, "Host": f"{m('host')}.example"},
        own=own,
        own_shown=True,
    )
    assert not _echoed(seen, callback_host)
    (pid,) = harness.provider._state._core._negotiations
    harness.drain()
    _expect(
        c,
        m,
        200,
        "GET",
        f"{negotiations}/{pid}?{m('qname')}={m('qvalue')}",
        headers=own_header,
        own=own,
        own_shown=True,
    )
    for path, body in (
        (
            f"{negotiations}/{pid}/events",
            _message(
                "ContractNegotiationEventMessage", providerPid=m("bodyprovider"), consumerPid=own, eventType="ACCEPTED"
            ),
        ),
        (
            f"{negotiations}/{pid}/events",
            _message(
                "ContractNegotiationEventMessage", providerPid=pid, consumerPid=m("bodyconsumer"), eventType="ACCEPTED"
            ),
        ),
        (
            f"{negotiations}/{pid}/events",
            _message("ContractNegotiationEventMessage", providerPid=pid, consumerPid=own, eventType=m("event")),
        ),
        (
            f"{negotiations}/{pid}/events",
            {
                **_message("ContractNegotiationEventMessage", providerPid=pid, consumerPid=own, eventType="ACCEPTED"),
                m("unknownkey"): m("unknown"),
            },
        ),
    ):
        # Errors about the owner's own resolved process carry its stored identifiers, never the body's.
        _expect(c, m, 400, "POST", path, json=body, headers=own_header, own=own, own_shown=True)
    _expect(c, m, 405, "PUT", f"{negotiations}/{pid}", json={m("body"): 1}, headers=own_header, own=own, own_shown=True)
    _expect(c, m, 404, "GET", f"{negotiations}/{pid}/{m('sub')}", headers=own_header, own=own)
    # Another party, addressing the owner's process with the owner's own consumerPid, learns nothing.
    _expect(c, m, 404, "GET", f"{negotiations}/{pid}", headers=other_header, own=own)
    _expect(
        c,
        m,
        404,
        "POST",
        f"{negotiations}/{pid}/events",
        json=_message("ContractNegotiationEventMessage", providerPid=pid, consumerPid=own, eventType="ACCEPTED"),
        headers=other_header,
        own=own,
    )
    _expect(c, m, 404, "PUT", f"{negotiations}/{pid}", headers=other_header, own=own)
    _expect(c, m, 404, "GET", f"{negotiations}/{m('unknownpid')}", headers=own_header, own=own)
    _expect(c, m, 404, "GET", f"{negotiations}/{_encoded(m('encodedpid'))}", headers=own_header, own=own)
    _expect(c, m, 404, "GET", f"{negotiations}/{m('newline')}%0A", headers=own_header, own=own)
    # Verification and the transfer, which reuses the same own consumerPid in its own area.
    agreement = harness.callbacks[-1][1]["agreement"]
    assert isinstance(agreement, dict)
    _expect(
        c,
        m,
        200,
        "POST",
        f"{negotiations}/{pid}/agreement/verification",
        json=_message("ContractAgreementVerificationMessage", providerPid=pid, consumerPid=own),
        headers=own_header,
        own=own,
    )
    harness.drain()

    def transfer(**members: JsonValue) -> dict[str, JsonValue]:
        defaults: dict[str, JsonValue] = {
            "consumerPid": own,
            "callbackAddress": CALLBACK,
            "agreementId": str(agreement["@id"]),
            "format": JSON_FORMAT,
        }
        return _message("TransferRequestMessage", **{**defaults, **members})

    _expect(
        c,
        m,
        404,
        "POST",
        f"{transfers}/request",
        json=transfer(agreementId=m("agreement")),
        headers=own_header,
        own=own,
    )
    _expect(c, m, 404, "POST", f"{transfers}/request", json=transfer(), headers=other_header, own=own)
    _expect(c, m, 400, "POST", f"{transfers}/request", json=transfer(format=m("format")), headers=own_header, own=own)
    _expect(
        c,
        m,
        400,
        "POST",
        f"{transfers}/request",
        json=transfer(callbackAddress=f"https://127.0.0.1/{m('loopback')}"),
        headers=own_header,
        own=own,
    )
    _expect(
        c,
        m,
        400,
        "POST",
        f"{transfers}/request",
        json=transfer(dataAddress={"endpoint": m("address")}),
        headers=own_header,
        own=own,
    )
    seen = _expect(
        c,
        m,
        201,
        "POST",
        f"{transfers}/request",
        json=transfer(callbackAddress=f"https://{callback_host}.example/t"),
        headers=own_header,
        own=own,
        own_shown=True,
    )
    harness.drain()
    (transfer_pid,) = harness.provider._state._core._transfers
    assert not _echoed(seen, callback_host)
    # A conflicting replay is refused on the creation path, before any own process is resolved.
    _expect(
        c,
        m,
        400,
        "POST",
        f"{transfers}/request",
        json=transfer(callbackAddress=f"https://{m('conflict')}.example/t"),
        headers=own_header,
        own=own,
    )
    _expect(
        c,
        m,
        200,
        "GET",
        f"{transfers}/{transfer_pid}?{m('qname')}={m('qvalue')}",
        headers=own_header,
        own=own,
        own_shown=True,
    )
    _expect(
        c,
        m,
        400,
        "POST",
        f"{transfers}/{transfer_pid}/start",
        json=_message("TransferStartMessage", providerPid=transfer_pid, consumerPid=m("startpid")),
        headers=own_header,
        own=own,
        own_shown=True,
    )
    _expect(c, m, 404, "GET", f"{transfers}/{transfer_pid}", headers=other_header, own=own)
    _expect(c, m, 404, "GET", f"{transfers}/{m('unknownpid')}", headers=own_header, own=own)
    _expect(c, m, 405, "DELETE", f"{transfers}/{transfer_pid}", headers=own_header, own=own, own_shown=True)
    _expect(c, m, 405, "DELETE", f"{transfers}/request?{m('qname')}={m('qvalue')}", headers=own_header, own=own)
    _expect(
        c,
        m,
        413,
        "POST",
        f"{transfers}/request",
        # The marker opens the body, inside the bytes read before the size cap.
        content=b'{"' + m("big").encode() + b'": "' + b"a" * (1024 * 1024) + b'"}',
        headers={**own_header, "Content-Type": "application/json"},
        own=own,
    )
    # A consumer termination's code and reason are accepted and never returned.
    second = harness.negotiate(owner, m("secondpid"), automatic=False)
    m.issued.clear()
    _expect(
        c,
        m,
        200,
        "POST",
        f"{negotiations}/{second}/termination",
        json=_message(
            "ContractNegotiationTerminationMessage",
            providerPid=second,
            consumerPid=harness.provider._state._core._negotiations[second].consumer_pid,
            code=m("code"),
            reason=[m("reason")],
        ),
        headers=own_header,
        own=own,
    )


def test_data_plane_responses_never_echo_the_request(harness: DataHarness) -> None:
    m = _Markers()
    c = harness.client
    token = harness.token()
    harness.secret_transfer(token)
    credential = harness.credential()
    _expect(c, m, 401, "GET", f"/data/{m('file')}")
    _expect(c, m, 401, "GET", f"/data/{m('file')}", headers={"Authorization": f"Bearer {m('credential')}"})
    _expect(c, m, 401, "GET", f"/data/{m('file')}", headers={"Authorization": f"Bearer {credential}"})
    _expect(c, m, 401, "GET", f"/data/{_encoded(m('fileenc'))}", headers={"Authorization": f"Bearer {credential}"})
    _expect(c, m, 401, "GET", DATA_PATH, headers={"Authorization": f"Bearer {m('credential')}"})
    _expect(c, m, 401, "GET", DATA_PATH, headers={"Authorization": f"{m('scheme')} {m('credential')}"})
    _expect(c, m, 400, "GET", DATA_PATH, headers={"Authorization": "Bearer  "})
    _expect(
        c,
        m,
        400,
        "GET",
        DATA_PATH,
        headers=[("Authorization", f"Bearer {m('one')}"), ("Authorization", f"Bearer {m('two')}")],
    )
    _expect(c, m, 405, "POST", f"{DATA_PATH}?{m('qname')}={m('qvalue')}", content=m("body").encode())
    _expect(c, m, 404, "GET", f"/data%0A{m('newline')}")
    _expect(
        c,
        m,
        200,
        "GET",
        f"{DATA_PATH}?{m('qname')}={m('qvalue')}",
        headers={
            "Authorization": f"Bearer {credential}",
            "Host": f"{m('host')}.example",
            "Accept": f"application/{m('accept')}",
            "Range": f"bytes={m('range')}",
            "If-None-Match": f'"{m("etag")}"',
        },
    )


def test_dsp_outer_guard_checks_root_path_and_non_utf8_query_before_endpoints(harness: DataHarness) -> None:
    async def raw_call(
        method: str, path: str, *, root_path: str = "", query_string: bytes = b""
    ) -> tuple[int, dict[str, str], dict[str, Any]]:
        messages: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            messages.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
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
        await harness.dsp_app(scope, receive, send)
        start = next(message for message in messages if message["type"] == "http.response.start")
        headers = {name.decode("latin-1").lower(): value.decode("latin-1") for name, value in start["headers"]}
        body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")
        return start["status"], headers, json.loads(body)

    status, headers, body = asyncio.run(raw_call("POST", "/session", root_path="/bad\x00root"))
    assert status == 404
    assert headers["content-type"] == "application/json"
    assert body["@type"] == "CatalogError"

    status, headers, body = asyncio.run(raw_call("POST", "/session", query_string=b"x=\xff"))
    assert status == 400
    assert headers["content-type"] == "application/json"
    assert body["@type"] == "CatalogError"
    assert body["code"] == "invalid-request"

    status, headers, body = asyncio.run(raw_call("GET", "/2025-1/negotiations/p1", query_string=b"x=\xff"))
    assert status == 400
    assert headers["content-type"] == "application/json"
    assert headers["cache-control"] == "no-store"
    assert body["@type"] == "ContractNegotiationError"
    assert body["code"] == "invalid-request"
