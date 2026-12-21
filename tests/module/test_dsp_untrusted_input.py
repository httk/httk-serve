"""The DSP boundary under untrusted input: limits, identifier syntax, callback admission and deep offers."""

import asyncio
import json
import logging
import threading
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import cast, get_type_hints

import pytest
from starlette.testclient import TestClient
from test_dsp_config import Party, config
from test_dsp_sessions import (
    BASE,
    CALLBACK,
    JSON_FORMAT,
    OFFER,
    ONE,
    TWO,
    Harness,
    _bearer,
    _message,
    _validated_error,
)
from test_http_webhook import _no_content_reader, _patch_getaddrinfo, _Writer

from httk.serve import ASGIAppMount, compose_asgi_apps
from httk.serve.dsp import (
    DEFAULT_DSP_LIMITS,
    DspLimits,
    DspProtocolError,
    DspProvider,
    DspPublicationRecord,
    JsonValue,
    SingleProcessMemoryStateHandler,
    create_dsp_app,
)
from httk.serve.dsp import provider as dsp_provider
from httk.serve.dsp.models import thaw_json
from httk.serve.http import DEFAULT_HTTP_LIMITS, HttpLimits, PinnedHttpsJsonPoster, WebhookTransportError
from httk.serve.http.webhook import _ResolvedAddress, _WebhookTarget

MIB = 1024 * 1024
IDENTIFIER_REASON = "{} must be a non-empty visible-ASCII identifier of bounded length"
CALLBACK_REASON = "callbackAddress must be an admissible HTTPS URL of bounded length"


def _provider(**options: object) -> DspProvider:
    """A provider of datasets ``one`` and ``two`` with the given constructor options."""
    return DspProvider(
        config(dsp_mount="/dsp"),
        publications=(DspPublicationRecord(dataset=ONE), DspPublicationRecord(dataset=TWO)),
        **{"state": SingleProcessMemoryStateHandler(), **options},  # type: ignore[arg-type]
    )


# Limits.


def test_the_default_dsp_limits_are_the_documented_values() -> None:
    assert dict(DEFAULT_DSP_LIMITS) == {
        "request_body_bytes": 1024 * 1024,
        "json_depth": 64,
        "identifier_length": 1024,
        "url_length": 2048,
        "processes_per_party": 1000,
        "processes": 100_000,
        "pending_callbacks_per_party": 16,
        "pending_callbacks": 1024,
        "callback_concurrency": 32,
        "callback_concurrency_per_host": 4,
        "pending_callback_wait_seconds": 2,
        "pending_callback_waiters_per_party": 16,
        "terminal_retention_seconds": 604_800,
        "agreement_retention_seconds": 2_592_000,
        "expired_party_grace_seconds": 3600,
    }
    # The structure names exactly the defaulted keys, and extends the shared HTTP limits.
    assert set(get_type_hints(DspLimits)) == set(DEFAULT_DSP_LIMITS)
    assert set(get_type_hints(HttpLimits)) == set(DEFAULT_HTTP_LIMITS) < set(DEFAULT_DSP_LIMITS)
    assert DspLimits.__total__ is False
    with pytest.raises(TypeError):
        DEFAULT_DSP_LIMITS["json_depth"] = 1  # type: ignore[index]


def test_the_provider_resolves_its_limits_once_and_exposes_them_read_only() -> None:
    assert dict(_provider().limits) == dict(DEFAULT_DSP_LIMITS)
    limits: DspLimits = {"identifier_length": 8, "callback_concurrency": 5}
    provider = _provider(limits=limits)
    assert provider.limits["identifier_length"] == 8
    assert provider.limits["callback_concurrency"] == 5
    assert provider.limits["url_length"] == DEFAULT_DSP_LIMITS["url_length"]
    assert set(provider.limits) == set(DEFAULT_DSP_LIMITS)
    with pytest.raises(TypeError):
        provider.limits["identifier_length"] = 9  # type: ignore[index]
    limits["identifier_length"] = 9  # the caller's mapping is copied, not retained
    assert provider.limits["identifier_length"] == 8
    with pytest.raises(AttributeError):
        provider.limits = {}  # type: ignore[misc]


@pytest.mark.parametrize(
    ("limits", "error"),
    [
        ({"open_processes": 10}, ValueError),
        ({"identifier_length": 0}, ValueError),
        ({"url_length": -1}, ValueError),
        ({"json_depth": True}, TypeError),
        ({"callback_concurrency": 2.0}, TypeError),
        ({"request_body_bytes": "1024"}, TypeError),
        ([("json_depth", 4)], TypeError),
    ],
)
def test_malformed_limits_are_refused_at_construction(limits: object, error: type[Exception]) -> None:
    with pytest.raises(error):
        _provider(limits=limits)


def test_the_default_callback_sender_is_bounded_by_the_callback_limits() -> None:
    provider = _provider(authenticator=_FixedParty("urn:example:party:a"))
    sender = provider._sender
    assert isinstance(sender, PinnedHttpsJsonPoster)
    assert sender._max_concurrency == 32
    assert sender._max_concurrency_per_host == 4
    assert sender._allow_private_addresses is False
    sender = _provider(limits={"callback_concurrency": 7, "callback_concurrency_per_host": 2})._sender
    assert isinstance(sender, PinnedHttpsJsonPoster)
    assert (sender._max_concurrency, sender._max_concurrency_per_host) == (7, 2)
    sender = _provider(allow_private_callback_addresses=True)._sender
    assert isinstance(sender, PinnedHttpsJsonPoster) and sender._allow_private_addresses is True
    with pytest.raises(TypeError):
        _provider(allow_private_callback_addresses=1)


@dataclass
class _RecordingSender:
    """A caller-supplied sender with a ``close`` method the provider must never call."""

    closed: int = 0

    async def __call__(self, url: str, document: dict[str, JsonValue]) -> int:
        return 204

    def close(self) -> None:
        self.closed += 1


def test_a_caller_supplied_sender_is_used_as_given() -> None:
    sender = _RecordingSender()
    provider = _provider(authenticator=_FixedParty("urn:example:party:a"), callback_sender=sender)
    assert provider._sender is sender
    assert provider._default_sender is None
    with TestClient(create_dsp_app(provider), base_url=BASE):
        pass
    assert provider._sender is sender
    assert sender.closed == 0


def test_shutdown_closes_the_providers_own_poster_and_keeps_the_provider_usable() -> None:
    provider = _provider(authenticator=_FixedParty("urn:example:party:a"), limits={"callback_concurrency": 3})
    first = provider._sender
    assert isinstance(first, PinnedHttpsJsonPoster)
    app = create_dsp_app(provider)
    with TestClient(app, base_url=BASE):
        assert provider._sender is first and not first._closed
    assert first._closed
    second = provider._sender
    assert isinstance(second, PinnedHttpsJsonPoster) and second is not first and not second._closed
    assert second._max_concurrency == 3
    with TestClient(app, base_url=BASE):
        assert provider._sender is second
    assert second._closed and provider._sender is not second


def test_only_the_last_running_application_closes_the_providers_own_poster(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shutting down one application leaves a delivery in flight through another one intact."""
    _patch_getaddrinfo(monkeypatch, "93.184.215.14")
    entered, release = threading.Event(), threading.Event()
    dials: list[str] = []

    async def connector(
        target: _WebhookTarget, _address: _ResolvedAddress, _timeout: float
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        dials.append(target.hostname)
        if len(dials) == 1:
            # The first attempt is held until the other application has shut
            # down and then fails, so the retry resolves through the poster again.
            entered.set()
            await asyncio.to_thread(release.wait, 10)
            raise WebhookTransportError("first attempt refused")
        return _no_content_reader(), cast("asyncio.StreamWriter", _Writer())

    monkeypatch.setattr(dsp_provider, "DefaultCallbackSender", partial(PinnedHttpsJsonPoster, connector=connector))
    party = "urn:example:party:a"
    provider = _provider(authenticator=_FixedParty(party), automatic_progression=False)
    poster = provider._sender
    assert isinstance(poster, PinnedHttpsJsonPoster)
    request = _message("ContractRequestMessage", consumerPid="c1", callbackAddress=CALLBACK, offer=OFFER)
    with ExitStack() as stack:
        a = stack.enter_context(TestClient(create_dsp_app(provider), base_url=BASE))
        b = stack.enter_context(TestClient(create_dsp_app(provider), base_url=BASE))
        created = a.post("/2025-1/negotiations/request", json=request, headers={"Authorization": "Party ok"})
        assert created.status_code == 201, created.text
        pid = created.json()["providerPid"]
        assert b.portal is not None
        delivery = b.portal.start_task_soon(provider.send_offer, pid)
        assert entered.wait(10)
        a.__exit__(None, None, None)
        assert provider._sender is poster and not poster._closed
        release.set()
        delivery.result(10)
        assert dials == ["consumer.example", "consumer.example"]
        state = b.get(f"/2025-1/negotiations/{pid}", headers={"Authorization": "Party ok"})
        assert state.json()["state"] == "OFFERED"
        b.__exit__(None, None, None)
        stack.pop_all()
    assert poster._closed and provider._sender is not poster


def _padded_catalogue_request(size: int) -> bytes:
    """A valid catalogue request of exactly ``size`` bytes, padded with JSON whitespace."""
    document = json.dumps(_message("CatalogRequestMessage")).encode()
    assert len(document) <= size
    return document + b" " * (size - len(document))


def test_the_dsp_body_limit_defaults_to_one_mebibyte() -> None:
    provider = _provider()
    with TestClient(create_dsp_app(provider), base_url=BASE) as client:
        headers = {"Content-Type": "application/json"}
        accepted = client.post("/2025-1/catalog/request", content=_padded_catalogue_request(MIB), headers=headers)
        assert accepted.status_code == 200, accepted.text
        refused = client.post("/2025-1/catalog/request", content=_padded_catalogue_request(MIB + 1), headers=headers)
        assert refused.status_code == 413
        document = _validated_error(refused)
        assert (document["@type"], document["code"]) == ("CatalogError", "invalid-message")
        assert document["reason"] == ["request body exceeds the size limit"]


def test_a_configured_body_limit_applies_to_every_dsp_area() -> None:
    with Harness() as harness:
        token = harness.token()
    provider = DspProvider(
        config(dsp_mount="/dsp"),
        publications=(DspPublicationRecord(dataset=ONE),),
        authenticator=harness.sessions,
        state=SingleProcessMemoryStateHandler(),
        callback_sender=_RecordingSender(),
        limits={"request_body_bytes": 512},
    )
    request = _message(
        "ContractRequestMessage", consumerPid="c1", callbackAddress=CALLBACK, offer=OFFER, padding="x" * 600
    )
    with TestClient(create_dsp_app(provider), base_url=BASE) as client:
        refused = client.post("/2025-1/negotiations/request", json=request, headers=_bearer(token))
    assert refused.status_code == 413
    document = _validated_error(refused)
    assert (document["@type"], document["providerPid"], document["consumerPid"]) == ("ContractNegotiationError", "", "")
    assert provider._state._core._negotiations == {}


def _nested(depth: int) -> JsonValue:
    """An array nested ``depth`` levels deep, built without recursion."""
    value: JsonValue = []
    for _level in range(depth - 1):
        value = [value]
    return value


def test_the_dsp_json_depth_defaults_to_64() -> None:
    with TestClient(create_dsp_app(_provider()), base_url=BASE) as client:
        # The top-level object is depth 1, so a filter nested 64 deep makes the document 65 deep.
        deep = client.post("/2025-1/catalog/request", json=_message("CatalogRequestMessage", filter=_nested(64)))
        assert deep.status_code == 400
        assert _validated_error(deep)["reason"] == ["request body nests deeper than the limit"]
        within = client.post("/2025-1/catalog/request", json=_message("CatalogRequestMessage", filter=_nested(63)))
        assert within.status_code == 400
        assert _validated_error(within)["reason"] != ["request body nests deeper than the limit"]


# Identifiers.


_BAD_IDENTIFIERS = {
    "empty": "",
    "space": "c 1",
    "cr": "c\r1",
    "lf": "c\n1",
    "crlf": "c1\r\nX-Injected: yes",
    "esc": "c\x1b[31m1",
    "nul": "c\x001",
    "del": "c\x7f1",
    "tab": "c\t1",
    "non_ascii": "c\u00e91",
    "bidi": "c\u202e1",
    "nbsp": "c\u00a01",
    "too_long": "c" * 1025,
}


@pytest.mark.parametrize("name", list(_BAD_IDENTIFIERS))
def test_consumer_pids_must_be_bounded_visible_ascii(name: str, caplog: pytest.LogCaptureFixture) -> None:
    value = _BAD_IDENTIFIERS[name]
    with Harness() as harness, caplog.at_level(logging.DEBUG):
        token = harness.token()
        _pid, agreement = harness.finalize(token)
        negotiations, transfers, callbacks = len(harness.provider._state._core._negotiations), 0, len(harness.callbacks)
        refused = harness.client.post(
            "/dsp/2025-1/negotiations/request",
            json=_message("ContractRequestMessage", consumerPid=value, callbackAddress=CALLBACK, offer=OFFER),
            headers=_bearer(token),
        )
        _assert_identifier_refusal(refused, "ContractNegotiationError", "consumerPid", value)
        for field_name, members in (
            ("consumerPid", {"consumerPid": value, "agreementId": agreement}),
            ("agreementId", {"consumerPid": "t1", "agreementId": value}),
        ):
            refused = harness.client.post(
                "/dsp/2025-1/transfers/request",
                json=_message("TransferRequestMessage", callbackAddress=CALLBACK, format=JSON_FORMAT, **members),
                headers=_bearer(token),
            )
            _assert_identifier_refusal(refused, "TransferError", field_name, value)
        harness.drain()
        assert len(harness.provider._state._core._negotiations) == negotiations
        assert len(harness.provider._state._core._transfers) == transfers
        assert len(harness.callbacks) == callbacks
    # Nothing about the refused requests is logged, let alone their raw control characters.
    assert not any(value and value in record.getMessage() for record in caplog.records)
    assert not any(_has_raw_control(record.getMessage()) for record in caplog.records)


def _assert_identifier_refusal(response, type_name: str, field_name: str, value: str) -> None:
    assert response.status_code == 400, response.text
    document = _validated_error(response)
    assert document["@type"] == type_name
    assert document["code"] == "invalid-message"
    assert document["reason"] == [IDENTIFIER_REASON.format(field_name)]
    assert (document["providerPid"], document["consumerPid"]) == ("", "")
    if value:
        assert value not in response.text and json.dumps(value)[1:-1] not in response.text


def _has_raw_control(text: str) -> bool:
    return any(ord(character) < 0x20 or 0x7F <= ord(character) <= 0x9F for character in text)


def test_identifiers_of_exactly_the_limit_are_accepted_and_the_limit_is_configurable() -> None:
    with Harness() as harness:
        token = harness.token()
        longest = "!" + "~" * 1022 + "!"
        pid = harness.negotiate(token, longest)
        assert harness.provider._state._core._negotiations[pid].consumer_pid == longest
    provider = _provider(
        authenticator=_FixedParty("urn:example:party:a"),
        callback_sender=_RecordingSender(),
        limits={"identifier_length": 4},
        automatic_progression=False,
    )
    request: dict[str, object] = dict(
        _message("ContractRequestMessage", consumerPid="abcd", callbackAddress=CALLBACK, offer=OFFER)
    )
    asyncio.run(provider.request_negotiation(request, consumer="urn:example:party:a"))
    with pytest.raises(DspProtocolError) as refusal:
        asyncio.run(provider.request_negotiation({**request, "consumerPid": "abcde"}, consumer="urn:example:party:a"))
    assert (refusal.value.status_code, refusal.value.code) == (400, "invalid-message")
    assert refusal.value.detail == IDENTIFIER_REASON.format("consumerPid")


def test_urn_uuid_process_identifiers_are_accepted() -> None:
    """DSP 2025-1 PIDs are strings or URNs; the Eclipse TCK uses ``urn:uuid:`` values."""
    with Harness() as harness:
        token = harness.token()
        pid = harness.negotiate(token, "urn:uuid:0d0c0b0a-0000-4000-8000-000000000001")
        assert harness.negotiation_state(token, pid) == "AGREED"


def test_a_failing_callback_logs_identifiers_without_raw_control_characters(caplog: pytest.LogCaptureFixture) -> None:
    with Harness(fail_callbacks=True) as harness, caplog.at_level(logging.DEBUG, logger="httk.serve.dsp"):
        token = harness.token()
        pid = harness.negotiate(token, "c1")
    failures = [record for record in caplog.records if "automatic DSP callback failed" in record.getMessage()]
    assert failures
    for record in caplog.records:
        assert not _has_raw_control(record.getMessage()), record.getMessage()
    # Identifiers are logged as Python literals, so any character they could hold shows escaped.
    assert f"providerPid={pid!r}" in failures[0].getMessage()
    assert "consumerPid='c1'" in failures[0].getMessage()


# The authenticated party.


@dataclass(frozen=True)
class _FixedParty:
    """An authenticator that authenticates ``Party ok`` as one fixed party identifier."""

    party: str
    expires_at: datetime | None = None

    @property
    def auth(self) -> dict[str, str]:
        return {"protocol": "urn:example:fixed-party", "version": "1"}

    def authenticate(self, authorization: str) -> Party | None:
        return Party(self.party, self.expires_at) if authorization == "Party ok" else None

    def challenge(self, authorizations: object) -> object:
        return type("Challenge", (), {"status_code": 401, "www_authenticate": "Party", "code": "c", "reason": "r"})()


@pytest.mark.parametrize(
    "party",
    ["urn:example:a b", "urn:example:a\r\nb", "urn:example:\x1b", "urn:example:\u00e9", "u" * 4097],
    ids=["space", "crlf", "esc", "non_ascii", "too_long"],
)
def test_a_party_that_is_not_an_identifier_is_an_internal_error(party: str, caplog: pytest.LogCaptureFixture) -> None:
    provider = _provider(authenticator=_FixedParty(party), callback_sender=_RecordingSender())
    app = compose_asgi_apps([ASGIAppMount("/dsp", create_dsp_app(provider))])
    request = _message("ContractRequestMessage", consumerPid="c1", callbackAddress=CALLBACK, offer=OFFER)
    with caplog.at_level(logging.DEBUG, logger="httk.serve.dsp"), TestClient(app, base_url=BASE) as client:
        responses = [
            client.post("/dsp/2025-1/negotiations/request", json=request, headers={"Authorization": "Party ok"}),
            client.get("/dsp/2025-1/transfers/urn:uuid:x", headers={"Authorization": "Party ok"}),
        ]
    for response in responses:
        assert response.status_code == 500
        document = _validated_error(response)
        assert (document["code"], document["reason"]) == ("internal-error", ["internal error"])
        assert (document["providerPid"], document["consumerPid"]) == ("", "")
        assert response.headers["cache-control"] == "no-store"
        assert party[:16] not in response.text
    assert provider._state._core._negotiations == {}
    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert len(errors) == len(responses)
    for record in errors:
        message = record.getMessage()
        assert repr(party[:64]) in message
        assert not _has_raw_control(message)
        assert len(message) < 200


@pytest.mark.parametrize("party", ["urn:example:party:a", "u" * 4096], ids=["ordinary", "fixed_bound"])
def test_the_party_bound_is_fixed_and_independent_of_the_identifier_limit(party: str) -> None:
    provider = _provider(
        authenticator=_FixedParty(party), callback_sender=_RecordingSender(), limits={"identifier_length": 8}
    )
    request = _message("ContractRequestMessage", consumerPid="c1", callbackAddress=CALLBACK, offer=OFFER)
    headers = {"Authorization": "Party ok"}
    with TestClient(create_dsp_app(provider), base_url=BASE) as client:
        accepted = client.post("/2025-1/negotiations/request", json=request, headers=headers)
        assert accepted.status_code == 201, accepted.text
        pid = accepted.json()["providerPid"]
        state = client.get(f"/2025-1/negotiations/{pid}", headers=headers)
        assert state.status_code == 200, state.text
        assert state.json()["consumerPid"] == "c1"
        refused = client.post("/2025-1/negotiations/request", json={**request, "consumerPid": "c" * 9}, headers=headers)
        assert refused.status_code == 400
        assert refused.json()["reason"] == [IDENTIFIER_REASON.format("consumerPid")]


# Callback addresses.


_REFUSED_CALLBACKS = {
    "private_v4": "https://10.0.0.1/callback",
    "loopback_v4": "https://127.0.0.1/callback",
    "loopback_v4_port": "https://127.0.0.1:8443/callback",
    "link_local_v4": "https://169.254.169.254/latest",
    "cgnat": "https://100.64.0.1/callback",
    "unspecified_v4": "https://0.0.0.0/callback",
    "loopback_v6": "https://[::1]/callback",
    "link_local_v6": "https://[fe80::1]/callback",
    "unique_local_v6": "https://[fd00::1]/callback",
    "mapped_v6": "https://[::ffff:127.0.0.1]/callback",
    "nat64": "https://[64:ff9b::7f00:1]/callback",
    "nat64_public": "https://[64:ff9b::5db8:d822]/callback",
    "documentation_v4": "https://192.0.2.1/callback",
    "localhost": "https://localhost/callback",
    "localhost_upper": "https://LOCALHOST/callback",
    "localhost_dot": "https://localhost./callback",
    "below_localhost": "https://api.localhost/callback",
    "decimal": "https://2130706433/callback",
    "hexadecimal": "https://0x7f000001/callback",
    "short_dotted": "https://127.1/callback",
    "octal": "https://0177.0.0.1/callback",
    "mixed_hex": "https://0x7f.0.0.1/callback",
    "too_long": "https://consumer.example/" + "a" * (2048 - len("https://consumer.example/") + 1),
    "query": "https://consumer.example/callback?x=1",
    "empty_query": "https://consumer.example/callback?",
    "fragment": "https://consumer.example/callback#f",
    "empty_fragment": "https://consumer.example/callback#",
    "userinfo": "https://user:secret@consumer.example/callback",
    "http": "http://consumer.example/callback",
    "port_zero": "https://consumer.example:0/callback",
    "port_too_large": "https://consumer.example:65536/callback",
    "empty_port": "https://consumer.example:/callback",
    "empty_port_no_path": "https://consumer.example:",
    "empty_port_v6": "https://[2606:4700::1111]:/callback",
    "non_ascii_path": "https://consumer.example/caf\u00e9",
    "space": "https://consumer.example/a b",
    "tab": "https://consumer.example/a\tb",
    "crlf": "https://consumer.example/a\r\nHost: evil",
    "esc": "https://consumer.example/\x1b",
    "zone": "https://[fe80::1%25eth0]/callback",
    "no_host": "https:///callback",
    "relative": "/callback",
    "empty": "",
    "not_a_string": ["https://consumer.example/callback"],
}


@pytest.mark.parametrize("name", list(_REFUSED_CALLBACKS))
def test_callback_addresses_are_refused_at_admission_without_creating_anything(name: str) -> None:
    value = _REFUSED_CALLBACKS[name]
    with Harness() as harness:
        token = harness.token()
        _pid, agreement = harness.finalize(token)
        negotiations, callbacks = len(harness.provider._state._core._negotiations), len(harness.callbacks)
        for path, type_name, members in (
            ("negotiations/request", "ContractNegotiationError", {"@type": "ContractRequestMessage", "offer": OFFER}),
            (
                "transfers/request",
                "TransferError",
                {"@type": "TransferRequestMessage", "agreementId": agreement, "format": JSON_FORMAT},
            ),
        ):
            body = {**_message(str(members["@type"])), **members, "consumerPid": "x1", "callbackAddress": value}
            response = harness.client.post(f"/dsp/2025-1/{path}", json=body, headers=_bearer(token))
            if isinstance(value, list):
                # A non-string callback address is already refused by the message schema.
                assert response.status_code == 400
                continue
            assert response.status_code == 400, (name, response.text)
            document = _validated_error(response)
            assert document["@type"] == type_name
            assert (document["code"], document["reason"]) == ("invalid-callback", [CALLBACK_REASON])
            assert (document["providerPid"], document["consumerPid"]) == ("", "")
            if value:
                assert value not in response.text
        harness.drain()
        assert len(harness.provider._state._core._negotiations) == negotiations
        assert harness.provider._state._core._transfers == {}
        assert len(harness.callbacks) == callbacks


@pytest.mark.parametrize(
    "value",
    [
        CALLBACK,
        "https://consumer.example",
        "https://consumer.example:8443/callback/",
        "https://93.184.216.34/callback",
        "https://[2606:2800:220:1:248:1893:25c8:1946]/callback",
        "https://b\u00fccher.example/callback",
        "https://1e100.example/callback",
        "https://localhost.example/callback",
        "https://consumer.example/" + "a" * (2048 - len("https://consumer.example/")),
    ],
)
def test_public_https_callback_addresses_are_admitted(value: str) -> None:
    with Harness() as harness:
        token = harness.token()
        response = harness.client.post(
            "/dsp/2025-1/negotiations/request",
            json=_message("ContractRequestMessage", consumerPid="c1", callbackAddress=value, offer=OFFER),
            headers=_bearer(token),
        )
        assert response.status_code == 201, response.text
        assert value not in response.text


def test_private_callback_addresses_are_admitted_only_when_the_provider_allows_them() -> None:
    request = _message(
        "ContractRequestMessage", consumerPid="c1", callbackAddress="https://localhost:8443", offer=OFFER
    )
    for allowed in (False, True):
        provider = _provider(
            authenticator=_FixedParty("urn:example:party:a"),
            callback_sender=_RecordingSender(),
            allow_private_callback_addresses=allowed,
            automatic_progression=False,
        )
        for address in ("https://localhost:8443", "https://127.0.0.1:8443/cb", "https://2130706433/cb"):
            message: dict[str, object] = {**request, "callbackAddress": address}
            if allowed:
                asyncio.run(provider.request_negotiation(message, consumer="urn:example:party:a"))
                continue
            with pytest.raises(DspProtocolError) as refusal:
                asyncio.run(provider.request_negotiation(message, consumer="urn:example:party:a"))
            assert refusal.value.code == "invalid-callback"
        # Length and structure are checked either way.
        with pytest.raises(DspProtocolError):
            asyncio.run(
                provider.request_negotiation(
                    {**request, "callbackAddress": "https://localhost/?q"}, consumer="urn:example:party:a"
                )
            )


def test_a_configured_url_length_bounds_callback_addresses() -> None:
    provider = _provider(
        authenticator=_FixedParty("urn:example:party:a"),
        callback_sender=_RecordingSender(),
        limits={"url_length": len(CALLBACK)},
        automatic_progression=False,
    )
    request: dict[str, object] = dict(
        _message("ContractRequestMessage", consumerPid="c1", callbackAddress=CALLBACK, offer=OFFER)
    )
    asyncio.run(provider.request_negotiation(request, consumer="urn:example:party:a"))
    with pytest.raises(DspProtocolError) as refusal:
        asyncio.run(
            provider.request_negotiation(
                {**request, "consumerPid": "c2", "callbackAddress": CALLBACK + "/"}, consumer="urn:example:party:a"
            )
        )
    assert (refusal.value.code, refusal.value.detail) == ("invalid-callback", CALLBACK_REASON)


# Deep offers through the Python API.


def _deep_object(depth: int, leaf: JsonValue) -> JsonValue:
    """An object nested ``depth`` levels deep with ``leaf`` at the bottom, built without recursion."""
    value: JsonValue = leaf
    for _level in range(depth):
        value = {"and": [value]}
    return value


@pytest.mark.parametrize(
    ("offer", "code"),
    [
        ({**OFFER, "permission": [{"action": "use", "constraint": _deep_object(100_000, "x")}]}, "invalid-offer"),
        ({**OFFER, "permission": [{"action": "use", "constraint": _deep_object(100_000, {"target": "x"})}]}, None),
        ({**OFFER, "obligation": _nested(200_000)}, "invalid-offer"),
    ],
    ids=["deep_member", "deep_target", "deep_array"],
)
def test_a_deep_python_offer_is_a_bad_request_not_a_recursion_error(offer: JsonValue, code: str | None) -> None:
    provider = _provider(
        authenticator=_FixedParty("urn:example:party:a"),
        callback_sender=_RecordingSender(),
        automatic_progression=False,
    )
    request: dict[str, object] = dict(
        _message("ContractRequestMessage", consumerPid="c1", callbackAddress=CALLBACK, offer=offer)
    )
    with pytest.raises(DspProtocolError) as refusal:
        asyncio.run(provider.request_negotiation(request, consumer="urn:example:party:a"))
    assert refusal.value.status_code == 400
    assert refusal.value.code == (code or "invalid-target")
    assert provider._state._core._negotiations == {}


def _reordered(value: JsonValue) -> JsonValue:
    """Copy a JSON value with every object's members in reverse order."""
    if isinstance(value, dict):
        return {key: _reordered(value[key]) for key in reversed(list(value))}
    if isinstance(value, list):
        return [_reordered(item) for item in value]
    return value


def test_the_stored_and_sent_offer_is_the_servers_serialization() -> None:
    party = "urn:example:party:a"
    sent: list[dict[str, JsonValue]] = []

    async def sender(_url: str, document: dict[str, JsonValue]) -> int:
        sent.append(document)
        return 204

    provider = _provider(authenticator=_FixedParty(party), callback_sender=sender, automatic_progression=False)
    _by_id, by_offer = provider._served_datasets()
    expected = provider.catalogue_policy.serialize_offer(by_offer[ONE.offer_id].offer, include_target=True)
    offer = _reordered(dict(OFFER))
    assert offer == expected and json.dumps(offer) != json.dumps(expected)
    request = _message("ContractRequestMessage", consumerPid="c1", callbackAddress=CALLBACK, offer=offer)

    async def exercise() -> None:
        created = await provider.request_negotiation(dict(request), consumer=party)
        pid = created["providerPid"]
        assert isinstance(pid, str)
        # The stored policy holds the server's members in the server's order, key for key.
        stored = thaw_json(provider._state._core._negotiations[pid].policy)
        assert json.dumps(stored) == json.dumps(expected)
        await provider.send_offer(pid)

    asyncio.run(exercise())
    assert [document["@type"] for document in sent] == ["ContractOfferMessage"]
    assert json.dumps(sent[0]["offer"]) == json.dumps(expected)


def test_offer_errors_carry_fixed_reasons() -> None:
    provider = _provider(
        authenticator=_FixedParty("urn:example:party:a"),
        callback_sender=_RecordingSender(),
        automatic_progression=False,
    )
    request: dict[str, object] = dict(
        _message("ContractRequestMessage", consumerPid="c1", callbackAddress=CALLBACK, offer=OFFER)
    )

    class Opaque:
        def __repr__(self) -> str:
            return "OpaqueMarker"

    for offer in ({**OFFER, "permission": [Opaque()]}, {**OFFER, "permission": [float("nan")]}):
        with pytest.raises(DspProtocolError) as refusal:
            asyncio.run(provider.request_negotiation({**request, "offer": offer}, consumer="urn:example:party:a"))
        assert (refusal.value.code, refusal.value.detail) == ("invalid-offer", "offer must hold only JSON values")


# Configuration.


@pytest.mark.parametrize(
    "mount", ["/dsp\n", "/d\rsp", "/d sp", "/dsp\t", "/d\x00sp", "/d\x7fsp", "/d\x85sp", "/d\u00e9sp", "/d\u202esp"]
)
def test_dsp_mount_refuses_whitespace_control_and_non_ascii_characters(mount: str) -> None:
    with pytest.raises(ValueError, match="dsp_mount must be a canonical root-relative mount path"):
        config(dsp_mount=mount)
