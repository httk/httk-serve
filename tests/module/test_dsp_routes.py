"""Route hardening of the DSP application: JSON 404, 405 and 500, no slash redirects, control characters."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import quote

import pytest
from starlette.testclient import TestClient
from starlette.types import Receive, Scope, Send
from test_dsp_config import config
from test_dsp_sessions import (
    BASE,
    CALLBACK,
    MISSING,
    OFFER,
    ONE,
    Harness,
    _bearer,
    _internal_error,
    _message,
    _Misbehaving,
    _validated_error,
    _wire,
)

from httk.serve import ASGIAppMount, compose_asgi_apps
from httk.serve.dsp import DspProvider, DspPublicationRecord, SingleProcessMemoryStateHandler, create_dsp_app


def _check_error(
    response, status: int, type_name: str, code: str, process: tuple[str, str] = ("", "")
) -> dict[str, object]:
    """Assert a DSP JSON error and the area's caching rule; return the document.

    A process-area document carries ``process``, the stored identifiers of the
    party's own addressed process, or empty ones.
    """
    assert response.status_code == status, response.text
    document = _validated_error(response)
    assert document["@type"] == type_name
    assert document["code"] == code
    if type_name == "CatalogError":
        assert "cache-control" not in response.headers
    else:
        assert (document["providerPid"], document["consumerPid"]) == process
        assert response.headers["cache-control"] == "no-store"
    return document


def test_a_catalogue_only_provider_answers_json_route_errors() -> None:
    provider = DspProvider(config(dsp_mount="/dsp"), publications=(DspPublicationRecord(dataset=ONE),))
    with TestClient(create_dsp_app(provider), base_url=BASE, follow_redirects=False) as client:
        _check_error(client.post("/2025-1/catalog/request/"), 404, "CatalogError", "not-found")
        method = client.get("/2025-1/catalog/request")
        _check_error(method, 405, "CatalogError", "method-not-allowed")
        assert method.headers["allow"] == "POST"
        _check_error(client.put("/2025-1/transfers/request"), 404, "TransferError", "not-found")


@contextmanager
def _client(harness: Harness, mode: str) -> Iterator[tuple[TestClient, str]]:
    """A client of the harness's DSP application served bare, mounted at ``/dsp``, or also under a root path."""
    if mode == "bare":
        with TestClient(harness.dsp_app, base_url=BASE, follow_redirects=False) as client:
            yield client, ""
        return
    if mode == "mounted":
        yield harness.client, "/dsp"
        return

    async def rooted(scope: Scope, receive: Receive, send: Send) -> None:
        # As behind a server root path, the prefix is in both root_path and path.
        if scope["type"] == "http":
            scope = {**scope, "root_path": "/api", "path": "/api" + scope["path"]}
        await harness.app(scope, receive, send)

    with TestClient(rooted, base_url=BASE, follow_redirects=False) as client:
        yield client, "/dsp"


@pytest.mark.parametrize("mode", ["bare", "mounted", "root_path"])
def test_unknown_paths_and_methods_answer_dsp_json_errors(mode: str) -> None:
    with Harness() as harness:
        token = harness.token()
        pid = harness.negotiate(token)
        own = _bearer(token)
        foreign = _bearer(harness.token())
        checks = [
            ("GET", "/2025-1/nope", {}, 404, "CatalogError", None),
            ("GET", "/nope", {}, 404, "CatalogError", None),
            ("POST", "/2025-1/catalog/request/", {}, 404, "CatalogError", None),
            ("GET", "/.well-known/dspace-version/", {}, 404, "CatalogError", None),
            ("GET", "/2025-1/catalog/request", {}, 405, "CatalogError", "POST"),
            ("POST", "/.well-known/dspace-version", {}, 405, "CatalogError", "GET, HEAD"),
            ("GET", f"/2025-1/negotiations/{pid}/nope", own, 404, "ContractNegotiationError", None),
            ("GET", f"/2025-1/negotiations/{pid}/", own, 404, "ContractNegotiationError", None),
            ("POST", f"/2025-1/negotiations/{pid}/events/", own, 404, "ContractNegotiationError", None),
            ("GET", f"/2025-1/negotiations/{pid}/events", own, 405, "ContractNegotiationError", "POST"),
            ("PUT", f"/2025-1/negotiations/{pid}", own, 405, "ContractNegotiationError", "GET, HEAD"),
            ("GET", "/2025-1/transfers/request", own, 404, "TransferError", None),
            # The provider-process route shadows the creation paths for other methods, but the
            # creation path itself allows only POST.
            ("PUT", "/2025-1/transfers/request", own, 405, "TransferError", "POST"),
            ("DELETE", "/2025-1/negotiations/request", own, 405, "ContractNegotiationError", "POST"),
        ]
        with _client(harness, mode) as (client, prefix):
            for method, path, headers, status, type_name, allow in checks:
                response = client.request(method, prefix + path, headers=headers)
                code = "not-found" if status == 404 else "method-not-allowed"
                # Only a 405 for the owner's own process carries its stored identifiers; nothing
                # else carries any, and none is ever taken from the route.
                process = (pid, "c1") if status == 405 and f"/{pid}" in path else ("", "")
                _check_error(response, status, type_name, code, process)
                assert response.headers.get("allow") == allow, (method, path)
                assert "location" not in response.headers
            # For the owner, an unrouted path under its process is the same 404 a foreign party gets.
            for suffix in ("/nope", "/"):
                path = f"{prefix}/2025-1/negotiations/{pid}{suffix}"
                assert _wire(client.get(path, headers=own)) == _wire(client.get(path, headers=foreign))


@pytest.mark.parametrize("mode", ["bare", "mounted", "root_path"])
@pytest.mark.parametrize("character", ["%0A", "%00", "%7F"])
def test_control_characters_answer_the_dsp_404_before_routing(mode: str, character: str) -> None:
    """Before the gate, the ``endpoints`` applications and every operation, in all placements."""
    with Harness() as harness:
        token = harness.token()
        pid = harness.negotiate(token)
        _pid, agreement = harness.finalize(token, "c2")
        transfer = harness.transfer(token, agreement, automatic=False).json()["providerPid"]
        negotiations = dict(harness.provider._state._core._negotiations)
        transfers = dict(harness.provider._state._core._transfers)
        callbacks = len(harness.callbacks)
        with _client(harness, mode) as (client, prefix):
            c = character
            transfer_request = _message(
                "TransferRequestMessage", consumerPid="t9", callbackAddress=CALLBACK, agreementId=agreement
            )
            checks = [
                ("POST", f"/2025-1/catalog/request{c}", _message("CatalogRequestMessage"), "CatalogError"),
                ("GET", f"/2025-1/catalog/datasets/{quote(ONE.dataset.id, safe='')}{c}", None, "CatalogError"),
                ("GET", f"/.well-known/dspace-version{c}", None, "CatalogError"),
                ("POST", f"/session{c}", None, "CatalogError"),
                ("GET", f"/2025-1/negotiations/{pid}{c}", None, "ContractNegotiationError"),
                ("POST", f"/2025-1/negotiations/{pid}{c}/termination", None, "ContractNegotiationError"),
                (
                    "POST",
                    f"/2025-1/negotiations/request{c}",
                    _message("ContractRequestMessage", consumerPid="c9", callbackAddress=CALLBACK, offer=OFFER),
                    "ContractNegotiationError",
                ),
                ("GET", f"/2025-1/transfers/{transfer}{c}", None, "TransferError"),
                ("POST", f"/2025-1/transfers/{transfer}{c}/start", None, "TransferError"),
                ("POST", f"/2025-1/transfers/request{c}", transfer_request, "TransferError"),
            ]
            # Without _RejectControlCharacters only the %0A paths reach an operation (Starlette's `$`
            # admits a final newline); %00 and %7F paths fall through to JSON route errors, so they
            # detect its removal only through the unauthenticated requests, which the gate would challenge.
            for method, path, body, type_name in checks:
                for headers in (_bearer(token), {}):
                    response = client.request(method, prefix + path, json=body, headers=headers)
                    if prefix and c == "%0A" and not path.endswith(c):
                        # A Mount's pattern admits a newline only at the end of the path, so the
                        # composing parent answers its own 404 and the DSP application is never reached.
                        assert response.status_code == 404
                        continue
                    document = _check_error(response, 404, type_name, "not-found")
                    if type_name != "CatalogError":
                        # A segment holding a control character is never echoed.
                        assert document["providerPid"] == ""
                    assert "www-authenticate" not in response.headers
                    assert "access_token" not in response.text
        assert harness.provider._state._core._negotiations == negotiations
        assert harness.provider._state._core._transfers == transfers
        assert len(harness.callbacks) == callbacks


def test_gate_failures_answer_the_json_500(caplog: pytest.LogCaptureFixture) -> None:
    """A malformed authenticator answer is raised by the gate, outside every operation.

    The exception is re-raised to the server, which logs it; the DSP application does not.
    """
    provider = DspProvider(
        config(dsp_mount="/dsp"),
        publications=(DspPublicationRecord(dataset=ONE),),
        authenticator=_Misbehaving(identity="urn:uuid:party"),  # type: ignore[arg-type]  # deliberately malformed
        state=SingleProcessMemoryStateHandler(),
    )
    app = compose_asgi_apps([ASGIAppMount("/dsp", create_dsp_app(provider))])
    with (
        caplog.at_level(logging.DEBUG, logger="httk.serve.dsp"),
        TestClient(app, base_url=BASE, raise_server_exceptions=False) as client,
    ):
        response = client.get(f"/dsp/2025-1/transfers/{MISSING}", headers=_bearer("token"))
    assert response.status_code == 500
    assert _validated_error(response) == _internal_error("TransferError", process=True)
    assert response.headers["cache-control"] == "no-store"
    assert "malformed" not in response.text
    logged = [record for record in caplog.records if record.name.startswith("httk.serve.dsp")]
    # Only the startup warning of a provider without an agreement store.
    assert [record.getMessage() for record in logged] == [
        (
            "the DSP provider has no agreement_store: the finalized agreements of parties that never expire are "
            "lost at a restart"
        )
    ]


def test_handler_failures_in_the_catalogue_answer_the_json_500() -> None:
    """An invalid publication source fails the catalogue request, which is not a process area."""
    with Harness() as harness:
        harness.republish(ONE, ONE)
        with TestClient(harness.app, base_url=BASE, raise_server_exceptions=False) as client:
            response = client.post("/dsp/2025-1/catalog/request", json=_message("CatalogRequestMessage"))
    assert response.status_code == 500
    assert _validated_error(response) == _internal_error("CatalogError")
    assert "cache-control" not in response.headers


def test_an_oversized_declared_body_answers_the_dsp_413(caplog: pytest.LogCaptureFixture) -> None:
    """A ``Content-Length`` above the default limit is refused with the area's DSP document, unread and unlogged."""
    oversized = {"Content-Length": str(16 * 1024 * 1024 + 1), "Content-Type": "application/json"}
    with Harness() as harness, caplog.at_level(logging.DEBUG):
        token = harness.token()
        cases = [
            ("/dsp/2025-1/catalog/request", {}, "CatalogError"),
            ("/dsp/2025-1/negotiations/request", _bearer(token), "ContractNegotiationError"),
        ]
        for path, headers, type_name in cases:
            response = harness.client.post(path, content=b"{}", headers={**headers, **oversized})
            assert response.status_code == 413, response.text
            document = _validated_error(response)
            assert document["@type"] == type_name
            assert (document["code"], document["reason"]) == (
                "invalid-message",
                ["request body exceeds the size limit"],
            )
        assert harness.provider._state._core._negotiations == {}
    assert not [record for record in caplog.records if record.exc_info is not None]
    assert "Traceback" not in caplog.text


def test_authentication_and_ownership_answer_before_the_body_limit() -> None:
    """The request boundary sits behind the gate: no party is 401, another party's process 404, then 413."""
    oversized = {"Content-Length": str(16 * 1024 * 1024 + 1), "Content-Type": "application/json"}
    with Harness() as harness:
        owner = harness.token()
        pid = harness.negotiate(owner)
        other = harness.token()
        anonymous = harness.client.post("/dsp/2025-1/negotiations/request", content=b"{}", headers=oversized)
        foreign = harness.client.post(
            f"/dsp/2025-1/negotiations/{quote(pid, safe='')}/termination",
            content=b"{}",
            headers={**_bearer(other), **oversized},
        )
        own = harness.client.post(
            f"/dsp/2025-1/negotiations/{quote(pid, safe='')}/termination",
            content=b"{}",
            headers={**_bearer(owner), **oversized},
        )
    assert anonymous.status_code == 401
    assert foreign.status_code == 404
    assert own.status_code == 413
    assert own.headers["cache-control"] == "no-store"
    document = _validated_error(own)
    assert (document["@type"], document["code"]) == ("ContractNegotiationError", "invalid-message")
    # The party's own process: the document carries its stored identifiers, as the adapter's errors do.
    assert document["providerPid"] == pid
