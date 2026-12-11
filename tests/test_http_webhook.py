"""Tests for the generic hardened webhook transport and delivery helpers."""

import asyncio
import ipaddress
import socket
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any, cast

import pytest

from httk.serve.http.webhook import (
    _REJECTED_NETWORKS,
    CallbackCapacityError,
    PinnedHttpsJsonPoster,
    WebhookTransportError,
    _embedded_ipv4,
    _parse_callback_url,
    _ResolvedAddress,
    _usable_addresses,
    _WebhookTarget,
    callback_host,
    check_callback_url,
    deliver_with_retries,
    is_public_unicast_address,
    join_url_path,
)
from httk.serve.jsondata import JsonValue


class _Transport:
    """Record whether the transport seam aborted its connection."""

    aborted = False

    def abort(self) -> None:
        """Simulate an immediate connection abort."""
        self.aborted = True


class _Writer:
    """Provide the minimal stream-writer API used by the transport seam."""

    def __init__(self) -> None:
        self.transport = _Transport()

    def write(self, _data: bytes) -> None:
        """Accept one request payload."""

    async def drain(self) -> None:
        """Simulate an immediately writable socket."""

    def close(self) -> None:
        """Simulate socket close."""

    async def wait_closed(self) -> None:
        """Simulate immediate socket shutdown."""


def _no_content_reader() -> asyncio.StreamReader:
    """Build a reader carrying one empty 204 response."""
    reader = asyncio.StreamReader()
    reader.feed_data(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n")
    reader.feed_eof()
    return reader


async def _resolver(_target: _WebhookTarget, _timeout: float) -> tuple[_ResolvedAddress, ...]:
    """Return one loopback address without applying the global-address filter."""
    return (_ResolvedAddress(socket.AF_INET, ("127.0.0.1", 443)),)


async def _connector(
    _target: _WebhookTarget,
    _address: _ResolvedAddress,
    _timeout: float,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Return a canned 204 response for any dialed address."""
    return _no_content_reader(), cast("asyncio.StreamWriter", _Writer())


def _patch_getaddrinfo(monkeypatch: pytest.MonkeyPatch, *hosts: str) -> None:
    """Replace blocking DNS resolution with a fixed answer set.

    The poster resolves with :func:`socket.getaddrinfo` in its own thread pool,
    so the stub replaces that function for the duration of the test.

    :param monkeypatch: Fixture used to shadow :func:`socket.getaddrinfo`.
    :param \\*hosts: Literal IPv4 or IPv6 addresses the stubbed resolution should return.
    """
    answers: list[tuple[int, int, int, str, tuple[str, int] | tuple[str, int, int, int]]] = [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (host, 443, 0, 0))
        if ":" in host
        else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, 443))
        for host in hosts
    ]

    def fake_getaddrinfo(
        _host: str,
        _port: int,
        *_args: object,
        **_kwargs: object,
    ) -> list[tuple[int, int, int, str, tuple[str, int] | tuple[str, int, int, int]]]:
        """Return the fixed answer set for any queried host and port."""
        return answers

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


def _recording_connector(
    dialed: list[tuple[str, int]],
) -> Callable[[_WebhookTarget, _ResolvedAddress, float], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]:
    """Build a connector that records each dialed address and returns a canned 204 response.

    :param dialed: List that receives one ``(host, port)`` entry per dialed address.
    :return: Connector seam compatible with the poster.
    """

    async def connector(
        _target: _WebhookTarget,
        address: _ResolvedAddress,
        _timeout: float,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Record the dialed address and return a canned 204 response."""
        assert isinstance(address.sockaddr, tuple)
        dialed.append((address.sockaddr[0], address.sockaddr[1]))
        return _no_content_reader(), cast("asyncio.StreamWriter", _Writer())

    return connector


def test_default_poster_rejects_a_resolved_private_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real resolver rejects a hostname resolving to a private address before dialing."""

    async def exercise() -> None:
        dialed: list[tuple[str, int]] = []
        _patch_getaddrinfo(monkeypatch, "10.0.0.5")
        poster = PinnedHttpsJsonPoster(connector=_recording_connector(dialed))
        with pytest.raises(WebhookTransportError, match="private or reserved"):
            await poster("https://rebind.example/callback", {"type": "test"})
        assert dialed == []

    asyncio.run(exercise())


def test_default_poster_rejects_a_resolved_loopback_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real resolver rejects a hostname resolving to a loopback address before dialing."""

    async def exercise() -> None:
        dialed: list[tuple[str, int]] = []
        _patch_getaddrinfo(monkeypatch, "127.0.0.1")
        poster = PinnedHttpsJsonPoster(connector=_recording_connector(dialed))
        with pytest.raises(WebhookTransportError, match="private or reserved"):
            await poster("https://rebind.example/callback", {"type": "test"})
        assert dialed == []

    asyncio.run(exercise())


def test_allow_private_addresses_accepts_a_resolved_private_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enabling private addresses lets the real resolver return a private address that is then dialed."""

    async def exercise() -> None:
        dialed: list[tuple[str, int]] = []
        _patch_getaddrinfo(monkeypatch, "10.0.0.5")
        poster = PinnedHttpsJsonPoster(allow_private_addresses=True, connector=_recording_connector(dialed))
        assert await poster("https://rebind.example/callback", {"type": "test"}) == 204
        assert dialed == [("10.0.0.5", 443)]

    asyncio.run(exercise())


def test_default_poster_rejects_a_resolution_mixing_private_and_global_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resolution containing any private address is rejected wholesale, never partially dialed."""

    async def exercise() -> None:
        dialed: list[tuple[str, int]] = []
        _patch_getaddrinfo(monkeypatch, "93.184.216.34", "10.0.0.5")
        poster = PinnedHttpsJsonPoster(connector=_recording_connector(dialed))
        with pytest.raises(WebhookTransportError, match="private or reserved"):
            await poster("https://rebind.example/callback", {"type": "test"})
        assert dialed == []

    asyncio.run(exercise())


def test_join_url_path_joins_bases_with_and_without_trailing_slash() -> None:
    """A fixed absolute path is appended exactly once regardless of a trailing slash."""
    assert join_url_path("https://consumer.example/callback", "/a/b") == "https://consumer.example/callback/a/b"
    assert join_url_path("https://consumer.example/callback/", "/a/b") == "https://consumer.example/callback/a/b"


def test_join_url_path_rejects_empty_base_and_non_canonical_path() -> None:
    """An empty base or a non-canonical absolute path is rejected."""
    with pytest.raises(ValueError, match="base_url must be a non-empty URL"):
        join_url_path("", "/a")
    with pytest.raises(ValueError, match="callback path must be a canonical absolute path"):
        join_url_path("https://consumer.example", "a")
    with pytest.raises(ValueError, match="callback path must be a canonical absolute path"):
        join_url_path("https://consumer.example", "/a//b")


def test_default_poster_rejects_a_private_literal_address() -> None:
    """The default policy rejects a private or reserved literal target before dialing."""

    async def exercise() -> None:
        poster = PinnedHttpsJsonPoster(resolver=_resolver, connector=_connector)
        with pytest.raises(WebhookTransportError, match="private or reserved"):
            await poster("https://127.0.0.1/callback", {"type": "test"})

    asyncio.run(exercise())


def test_allow_private_addresses_accepts_a_private_literal_address() -> None:
    """Enabling private addresses accepts a target the default policy rejects."""

    async def exercise() -> None:
        poster = PinnedHttpsJsonPoster(allow_private_addresses=True, resolver=_resolver, connector=_connector)
        assert await poster("https://127.0.0.1/callback", {"type": "test"}) == 204

    asyncio.run(exercise())


def test_deliver_with_retries_returns_on_a_first_attempt_success() -> None:
    """A 2xx status on the first attempt completes delivery without a retry."""

    async def exercise() -> None:
        calls = 0

        async def sender(_url: str, _document: dict[str, JsonValue]) -> int:
            nonlocal calls
            calls += 1
            return 204

        await deliver_with_retries(sender, "https://consumer.example/callback", {})
        assert calls == 1

    asyncio.run(exercise())


def test_deliver_with_retries_recovers_on_a_later_attempt() -> None:
    """A non-2xx status is retried within the attempt budget until a 2xx is seen."""

    async def exercise() -> None:
        responses = iter([500, 204])

        async def sender(_url: str, _document: dict[str, JsonValue]) -> int:
            return next(responses)

        await deliver_with_retries(sender, "https://consumer.example/callback", {})

    asyncio.run(exercise())


def test_deliver_with_retries_fails_after_exhausting_the_attempt_budget() -> None:
    """Repeated non-2xx statuses fail with the last observed status detail."""

    async def exercise() -> None:
        calls = 0

        async def sender(_url: str, _document: dict[str, JsonValue]) -> int:
            nonlocal calls
            calls += 1
            return 500

        with pytest.raises(WebhookTransportError, match="callback returned HTTP 500"):
            await deliver_with_retries(sender, "https://consumer.example/callback", {})
        assert calls == 2

    asyncio.run(exercise())


def test_deliver_with_retries_reports_a_transport_error_detail() -> None:
    """A transport error inside the sender surfaces its detail after the budget."""

    async def exercise() -> None:
        async def sender(_url: str, _document: dict[str, JsonValue]) -> int:
            raise WebhookTransportError("offline")

        with pytest.raises(WebhookTransportError, match="offline"):
            await deliver_with_retries(sender, "https://consumer.example/callback", {}, attempts=1)

    asyncio.run(exercise())


def test_deliver_with_retries_rejects_a_boolean_status() -> None:
    """A boolean masquerading as an integer status is rejected by the guard."""

    async def exercise() -> None:
        async def sender(_url: str, _document: dict[str, JsonValue]) -> bool:
            return True

        with pytest.raises(WebhookTransportError, match="did not return an HTTP status code"):
            await deliver_with_retries(sender, "https://consumer.example/callback", {}, attempts=1)  # type: ignore[arg-type]

    asyncio.run(exercise())


def test_deliver_with_retries_rejects_a_non_2xx_final_status() -> None:
    """A single 4xx attempt fails without a retry when the budget is one."""

    async def exercise() -> None:
        async def sender(_url: str, _document: dict[str, JsonValue]) -> int:
            return 404

        with pytest.raises(WebhookTransportError, match="callback returned HTTP 404"):
            await deliver_with_retries(sender, "https://consumer.example/callback", {}, attempts=1)

    asyncio.run(exercise())


# The explicit callback address policy.

REJECTED_TABLE = [
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.88.99.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/4",
    "240.0.0.0/4",
    "::/128",
    "::1/128",
    "::/96",
    "::ffff:0:0/96",
    "::ffff:0:0:0/96",
    "64:ff9b::/96",
    "64:ff9b:1::/48",
    "100::/64",
    "2001::/32",
    "2001:2::/48",
    "2001:10::/28",
    "2001:20::/28",
    "2001:db8::/32",
    "2002::/16",
    "3fff::/20",
    "5f00::/16",
    "fc00::/7",
    "fe80::/10",
    "fec0::/10",
    "ff00::/8",
]

TEREDO = "2001:0:4136:e378:8000:63bf:3fff:fdd2"
"""A Teredo address whose server is 65.54.227.120 and whose (obfuscated) client is 192.0.2.45."""

# One address inside each table row, at its edges where they differ, and embedded forms.
REJECTED = [
    "0.0.0.0",
    "0.255.255.255",
    "10.0.0.0",
    "10.255.255.255",
    "100.64.0.0",
    "100.127.255.255",
    "127.0.0.1",
    "127.255.255.255",
    "169.254.0.0",
    "169.254.169.254",
    "169.254.255.255",
    "172.16.0.0",
    "172.31.255.255",
    "192.0.0.0",
    "192.0.0.255",
    "192.0.2.1",
    "192.88.99.1",
    "192.168.0.1",
    "192.168.255.255",
    "198.18.0.0",
    "198.19.255.255",
    "198.51.100.1",
    "203.0.113.1",
    "224.0.0.1",
    "239.255.255.255",
    "240.0.0.0",
    "255.255.255.255",
    "::",
    "::1",
    "::7f00:1",
    "::808:808",
    "::ffff:127.0.0.1",
    "::ffff:8.8.8.8",
    "::ffff:0:7f00:1",
    "::ffff:0:808:808",
    "64:ff9b::7f00:1",
    "64:ff9b::a9fe:a9fe",
    "64:ff9b::808:808",
    "64:ff9b:1::1",
    "64:ff9b:1:ffff:ffff:ffff:ffff:ffff",
    "100::1",
    "100::ffff:ffff:ffff:ffff",
    "2001::1",
    TEREDO,
    "2001:2::1",
    "2001:10::1",
    "2001:1f:ffff::1",
    "2001:20::1",
    "2001:2f:ffff::1",
    "2001:db8::1",
    "2001:db8:ffff::1",
    "2002:7f00:1::1",
    "2002:808:808::1",
    "3fff::1",
    "3fff:fff:ffff::1",
    "5f00::1",
    "fc00::1",
    "fdff:ffff::1",
    "fe80::1",
    "febf:ffff::1",
    "fec0::1",
    "feff::1",
    "ff02::1",
    "ff0e::1",
]

# Global unicast just outside the rows that border it, and well-known public addresses.
ACCEPTED = [
    "1.0.0.0",
    "9.255.255.255",
    "11.0.0.0",
    "100.63.255.255",
    "100.128.0.0",
    "126.255.255.255",
    "128.0.0.0",
    "169.253.255.255",
    "169.255.0.0",
    "172.15.255.255",
    "172.32.0.0",
    "192.0.1.0",
    "192.0.3.0",
    "192.88.98.255",
    "192.88.100.0",
    "192.167.255.255",
    "192.169.0.0",
    "198.17.255.255",
    "198.20.0.0",
    "198.51.99.255",
    "198.51.101.0",
    "203.0.112.255",
    "203.0.114.0",
    "223.255.255.255",
    "93.184.215.14",
    "8.8.8.8",
    "2001:1::1",
    "2001:2:1::1",
    "2001:f:ffff::1",
    "2001:30::1",
    "2001:db7:ffff::1",
    "2001:db9::1",
    "2001:4860:4860::8888",
    "2003::1",
    "2606:4700::1111",
    "3ffe:ffff::1",
    "3fff:1000::1",
]


def test_the_rejected_network_table_is_pinned() -> None:
    """The policy table is exactly the agreed one, identically on every interpreter."""
    # Compared as networks: Python 3.13 renders ::ffff:0:0/96 as ::ffff:0.0.0.0/96.
    assert list(_REJECTED_NETWORKS) == [ipaddress.ip_network(network) for network in REJECTED_TABLE]


@pytest.mark.parametrize("address", REJECTED)
def test_addresses_inside_the_table_or_embedding_one_are_rejected(address: str) -> None:
    """Every row rejects its members, and IPv4-embedding IPv6 forms are rejected."""
    assert is_public_unicast_address(address) is False


@pytest.mark.parametrize("address", ACCEPTED)
def test_public_unicast_addresses_are_accepted(address: str) -> None:
    """Addresses outside every row, including just outside bordering rows, are accepted."""
    assert is_public_unicast_address(address) is True


@pytest.mark.parametrize(
    ("address", "embedded"),
    [
        ("64:ff9b::7f00:1", ["127.0.0.1"]),
        ("64:ff9b::a9fe:a9fe", ["169.254.169.254"]),
        ("64:ff9b:1:a00:0:100::", ["10.0.0.1"]),
        ("64:ff9b:1:c000:2:2100::", ["192.0.2.33"]),
        ("64:ff9b:1::a00:1", ["0.0.0.0"]),
        ("::ffff:127.0.0.1", ["127.0.0.1"]),
        ("::ffff:0:7f00:1", ["127.0.0.1"]),
        ("::7f00:1", ["127.0.0.1"]),
        ("2002:7f00:1::1", ["127.0.0.1"]),
        (TEREDO, ["65.54.227.120", "192.0.2.45"]),
        ("2606:4700::1111", []),
    ],
)
def test_embedded_ipv4_addresses_are_extracted(address: str, embedded: list[str]) -> None:
    """Mapped, translated, compatible, NAT64, 6to4 and Teredo forms yield their IPv4 addresses."""
    assert [str(value) for value in _embedded_ipv4(ipaddress.IPv6Address(address))] == embedded


@pytest.mark.parametrize(
    "value",
    ["fe80::1%eth0", "2606:4700::1111%eth0", "2606:4700::1111%1", "example.com", "", "1.2.3", "01.2.3.4", " 8.8.8.8"],
)
def test_scoped_and_unparseable_addresses_are_rejected(value: str) -> None:
    """A zone index, a name, or anything not a plain textual address is never public unicast."""
    assert is_public_unicast_address(value) is False


@pytest.mark.parametrize("value", [134744072, b"\x08\x08\x08\x08", None])
def test_non_text_addresses_are_rejected(value: object) -> None:
    """Integers and packed bytes, which ``ipaddress`` would accept, are not textual addresses."""
    assert is_public_unicast_address(value) is False  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "url",
    [
        "https://[64:ff9b::7f00:1]/cb",
        "https://[::ffff:127.0.0.1]/cb",
        "https://[2002:7f00:1::1]/cb",
        f"https://[{TEREDO}]/cb",
        "https://[ff02::1]/cb",
        "https://[fec0::1]/cb",
        "https://224.0.0.1/cb",
        "https://100.64.0.1/cb",
    ],
)
def test_url_literals_are_checked_against_the_table_at_parse(url: str) -> None:
    """The same policy rejects literal hosts before any resolution."""
    with pytest.raises(WebhookTransportError, match="private or reserved"):
        _parse_callback_url(url)
    assert _parse_callback_url(url, allow_private_addresses=True).hostname


def test_public_url_literals_pass_the_parse_step() -> None:
    """Public IPv4 and IPv6 literals pass; DNS names are left to resolution."""
    assert _parse_callback_url("https://93.184.215.14/cb").hostname == "93.184.215.14"
    assert _parse_callback_url("https://[2606:4700::1111]/cb").host_header == "[2606:4700::1111]"
    assert _parse_callback_url("https://consumer.example/cb").hostname == "consumer.example"


def test_callback_host_is_the_key_of_the_posters_per_host_slots() -> None:
    """Host keys ignore case, port and path, and are the keys of the poster's own per-host slots."""
    url = "https://B\u00fccher.Example:8443/callback"
    assert callback_host(url) == "xn--bcher-kva.example"
    assert callback_host("https://B\u00dcCHER.example/other") == callback_host(url)
    assert callback_host("https://[2606:4700::1111]/cb") == "2606:4700::1111"
    assert callback_host("https://127.0.0.1/cb") == "127.0.0.1"
    with pytest.raises(WebhookTransportError):
        callback_host("http://consumer.example/cb")

    async def exercise() -> None:
        connected = asyncio.Event()

        async def stalled(
            _target: _WebhookTarget, _address: _ResolvedAddress, _timeout: float
        ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            connected.set()
            await asyncio.sleep(3600)
            raise AssertionError("unreachable")

        poster = PinnedHttpsJsonPoster(max_concurrency_per_host=1, resolver=_public_resolver, connector=stalled)
        delivery = asyncio.create_task(poster(url, {"ok": True}))
        await connected.wait()
        assert set(poster._host_slots) == {callback_host(url)}
        delivery.cancel()
        with pytest.raises(asyncio.CancelledError):
            await delivery
        assert poster._host_slots == {}

    asyncio.run(exercise())


_INADMISSIBLE_CALLBACK_URLS = [
    "http://consumer.example/cb",
    "https:///cb",
    "https://user@consumer.example/cb",
    "https://consumer.example/cb?",
    "https://consumer.example/cb?x=1",
    "https://consumer.example/cb#",
    "https://consumer.example:/cb",
    "https://consumer.example:",
    "https://[2606:4700::1111]:/cb",
    "https://consumer.example:0/cb",
    "https://consumer.example:65536/cb",
    "https://consumer.example/a b",
    "https://consumer.example/\x1b",
    "https://127.0.0.1/cb",
    "https://localhost/cb",
    "https://LocalHost./cb",
    "https://api.localhost/cb",
    "https://2130706433/cb",
    "https://0x7f000001/cb",
    "https://127.1/cb",
]


@pytest.mark.parametrize("url", _INADMISSIBLE_CALLBACK_URLS)
def test_check_callback_url_refuses_inadmissible_urls_with_fixed_text(url: str) -> None:
    """Each refusal is a ``WebhookTransportError`` whose detail never repeats the URL."""
    with pytest.raises(WebhookTransportError) as refusal:
        check_callback_url(url)
    assert url not in refusal.value.detail and "consumer" not in refusal.value.detail


def test_check_callback_url_admits_public_urls_and_private_ones_only_when_allowed() -> None:
    """Public names and literals pass without resolution; the local policy is skipped on request."""
    for url in ("https://consumer.example/cb", "https://93.184.215.14:8443/cb", "https://1e100.example"):
        assert check_callback_url(url) is None
    for url in ("https://localhost:8443", "https://127.0.0.1/cb", "https://2130706433/cb"):
        check_callback_url(url, allow_private_addresses=True)
    for url in ("https://consumer.example:/cb", "https://consumer.example/cb?"):
        with pytest.raises(WebhookTransportError):
            check_callback_url(url, allow_private_addresses=True)


def test_the_poster_applies_the_local_name_policy_before_resolving() -> None:
    """A direct delivery refuses local names and numeric shorthands, so one host cannot hold two slot keys."""

    async def never_resolve(*_args: object) -> object:
        raise AssertionError("a refused URL must not be resolved")

    async def exercise(url: str) -> None:
        poster = PinnedHttpsJsonPoster(resolver=never_resolve, connector=_connector)
        try:
            await poster(url, {})
        finally:
            poster.close()

    for url in ("https://localhost/cb", "https://134.1/cb", "https://0x86000001/cb"):
        with pytest.raises(WebhookTransportError, match="local host"):
            asyncio.run(exercise(url))


def test_the_poster_parse_refuses_an_empty_port_and_empty_delimiters() -> None:
    """The delivery-time parse shares the admission rules for ambiguous URL syntax."""
    for url in ("https://consumer.example:/cb", "https://consumer.example/cb?", "https://consumer.example/cb#"):
        with pytest.raises(WebhookTransportError):
            _parse_callback_url(url)


def test_resolved_answers_are_checked_against_the_table() -> None:
    """Every resolved answer passes the same policy, and a non-numeric answer is never dialed."""
    stream = socket.SOCK_STREAM
    assert _usable_addresses([(socket.AF_INET, stream, 6, "", ("93.184.215.14", 443))]) == (
        _ResolvedAddress(socket.AF_INET, ("93.184.215.14", 443)),
    )
    rejected: list[tuple[object, ...]] = [
        (socket.AF_INET6, stream, 6, "", ("64:ff9b::7f00:1", 443, 0, 0)),
        (socket.AF_INET6, stream, 6, "", ("::ffff:10.0.0.1", 443, 0, 0)),
        (socket.AF_INET6, stream, 6, "", ("ff02::1", 443, 0, 0)),
        (socket.AF_INET6, stream, 6, "", ("2606:4700::1111", 443, 0, 3)),
        (socket.AF_INET, stream, 6, "", ("224.0.0.1", 443)),
    ]
    for answer in rejected:
        with pytest.raises(WebhookTransportError, match="private or reserved"):
            _usable_addresses([(socket.AF_INET, stream, 6, "", ("93.184.215.14", 443)), answer])  # type: ignore[list-item]
    malformed: list[tuple[object, ...]] = [
        (socket.AF_INET, stream, 6, "", ("consumer.example", 443)),
        (socket.AF_INET, stream, 6, "", ("2606:4700::1111", 443)),
        (socket.AF_INET6, stream, 6, "", ("93.184.215.14", 443, 0, 0)),
        (socket.AF_INET6, stream, 6, "", ("2606:4700::1111", 443)),
        (socket.AF_INET, stream, 6, "", ("93.184.215.14", "443")),
        (socket.AF_INET, stream, 6, "", ("93.184.215.14", True)),
        (socket.AF_INET, stream, 6, "", "93.184.215.14"),
        (socket.AF_INET, stream),
    ]
    for answer in malformed:
        with pytest.raises(WebhookTransportError, match="malformed address"):
            _usable_addresses([answer])  # type: ignore[list-item]
        with pytest.raises(WebhookTransportError, match="malformed address"):
            _usable_addresses([answer], allow_private_addresses=True)  # type: ignore[list-item]
    assert _usable_addresses(
        [
            (socket.AF_INET, stream, 6, "", ("10.0.0.5", 443)),
            (socket.AF_INET6, stream, 6, "", ("fe80::1%eth0", 443, 0, 2)),
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("127.0.0.1", 443)),
        ],
        allow_private_addresses=True,
    ) == (
        _ResolvedAddress(socket.AF_INET, ("10.0.0.5", 443)),
        _ResolvedAddress(socket.AF_INET6, ("fe80::1%eth0", 443, 0, 2)),
    )


def test_default_poster_rejects_a_resolved_nat64_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """A name resolving to NAT64 loopback is refused before dialing."""

    async def exercise() -> None:
        dialed: list[tuple[str, int]] = []
        _patch_getaddrinfo(monkeypatch, "64:ff9b::7f00:1")
        poster = PinnedHttpsJsonPoster(connector=_recording_connector(dialed))
        with pytest.raises(WebhookTransportError, match="private or reserved"):
            await poster("https://rebind.example/callback", {"type": "test"})
        assert dialed == []

    asyncio.run(exercise())


# Capacity, fairness and the bounded resolver.


def _slow_connector(delay: float, log: list[str] | None = None) -> Callable[..., Awaitable[Any]]:
    """Build a connector that holds the delivery for ``delay`` seconds before a 204."""

    async def connector(
        target: _WebhookTarget, _address: _ResolvedAddress, _timeout: float
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if log is not None:
            log.append(f"start {target.hostname}")
        await asyncio.sleep(delay)
        if log is not None:
            log.append(f"end {target.hostname}")
        return _no_content_reader(), cast("asyncio.StreamWriter", _Writer())

    return connector


def _public_resolver(_target: _WebhookTarget, _timeout: float) -> Awaitable[tuple[_ResolvedAddress, ...]]:
    """Resolve any name to one public address immediately."""

    async def resolve() -> tuple[_ResolvedAddress, ...]:
        return (_ResolvedAddress(socket.AF_INET, ("93.184.215.14", 443)),)

    return resolve()


def test_waiting_for_capacity_does_not_count_against_the_total_timeout() -> None:
    """Deliveries queued behind a slow host wait longer than ``total_timeout`` and still succeed."""

    async def exercise() -> None:
        poster = PinnedHttpsJsonPoster(
            total_timeout=0.5, max_concurrency=1, resolver=_public_resolver, connector=_slow_connector(0.1)
        )
        loop = asyncio.get_running_loop()
        started = loop.time()
        statuses = await asyncio.gather(*(poster(f"https://h{index}.example/cb", {}) for index in range(7)))
        assert statuses == [204] * 7
        # The last delivery waited for six others, longer than its own total_timeout.
        assert loop.time() - started >= 0.6
        assert not poster._semaphore.locked()

    asyncio.run(exercise())


def test_queue_timeout_raises_a_capacity_error_without_attempting_delivery() -> None:
    """With ``queue_timeout`` set, a delivery that cannot get a slot fails with a fixed detail."""

    async def exercise() -> None:
        release = asyncio.Event()
        attempts: list[str] = []

        async def connector(
            target: _WebhookTarget, _address: _ResolvedAddress, _timeout: float
        ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            attempts.append(target.hostname)
            await release.wait()
            return _no_content_reader(), cast("asyncio.StreamWriter", _Writer())

        poster = PinnedHttpsJsonPoster(
            max_concurrency=1, queue_timeout=0.05, resolver=_public_resolver, connector=connector
        )
        first = asyncio.create_task(poster("https://slow.example/cb", {}))
        while not attempts:
            await asyncio.sleep(0)
        with pytest.raises(CallbackCapacityError) as caught:
            await poster("https://other.example/cb", {})
        assert isinstance(caught.value, WebhookTransportError)
        assert caught.value.detail == "callback delivery timed out waiting for capacity"
        assert attempts == ["slow.example"]
        release.set()
        assert await first == 204
        assert not poster._semaphore.locked()

    asyncio.run(exercise())


def test_capacity_errors_end_retries_and_propagate_unchanged() -> None:
    """``deliver_with_retries`` does not retry a capacity error and re-raises the very object."""

    async def exercise() -> None:
        calls = 0
        raised = CallbackCapacityError("callback delivery timed out waiting for capacity")

        async def sender(_url: str, _document: dict[str, JsonValue]) -> int:
            nonlocal calls
            calls += 1
            raise raised

        with pytest.raises(CallbackCapacityError) as caught:
            await deliver_with_retries(sender, "https://consumer.example/callback", {}, attempts=3)
        assert caught.value is raised
        assert calls == 1

    asyncio.run(exercise())


def test_the_last_transport_failure_is_reraised_as_the_same_object() -> None:
    """Other failures are retried; the last one keeps its identity and therefore its type."""

    class _PeerClosed(WebhookTransportError):
        pass

    async def exercise() -> None:
        failures = [WebhookTransportError("callback returned HTTP 503"), _PeerClosed("peer closed")]

        async def sender(_url: str, _document: dict[str, JsonValue]) -> int:
            raise failures.pop(0)

        last = failures[-1]
        with pytest.raises(_PeerClosed) as caught:
            await deliver_with_retries(sender, "https://consumer.example/callback", {})
        assert caught.value is last

    asyncio.run(exercise())


def test_per_host_slots_serialize_one_host_and_are_evicted_when_idle() -> None:
    """One host is bounded separately from others, and its slot entry disappears when unused."""

    async def exercise() -> None:
        log: list[str] = []
        poster = PinnedHttpsJsonPoster(
            max_concurrency=4,
            max_concurrency_per_host=1,
            resolver=_public_resolver,
            connector=_slow_connector(0.05, log),
        )
        results = await asyncio.gather(
            poster("https://same.example/a", {}),
            poster("https://SAME.example/b", {}),
            poster("https://other.example/c", {}),
        )
        assert results == [204, 204, 204]
        assert log[:2] == ["start same.example", "start other.example"]
        same = [entry for entry in log if entry.endswith("same.example")]
        assert same == ["start same.example", "end same.example", "start same.example", "end same.example"]
        assert poster._host_slots == {}

        release = asyncio.Event()

        async def held(
            _target: _WebhookTarget, _address: _ResolvedAddress, _timeout: float
        ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            await release.wait()
            return _no_content_reader(), cast("asyncio.StreamWriter", _Writer())

        bounded = PinnedHttpsJsonPoster(
            max_concurrency_per_host=1, queue_timeout=0.05, resolver=_public_resolver, connector=held
        )
        first = asyncio.create_task(bounded("https://same.example/a", {}))
        await asyncio.sleep(0.01)
        assert set(bounded._host_slots) == {"same.example"}
        with pytest.raises(CallbackCapacityError):
            await bounded("https://same.example/b", {})
        assert bounded._host_slots["same.example"].users == 1
        release.set()
        assert await first == 204
        assert bounded._host_slots == {}
        for index in range(50):
            assert await bounded(f"https://h{index}.example/cb", {}) == 204
        assert bounded._host_slots == {}

    asyncio.run(exercise())


def test_a_stuck_resolver_keeps_its_slot_until_it_returns() -> None:
    """A resolution that overruns its deadline holds the global slot until the resolver completes."""

    async def exercise() -> None:
        unblock = asyncio.Event()
        resolutions = 0

        async def stuck_resolver(_target: _WebhookTarget, _timeout: float) -> tuple[_ResolvedAddress, ...]:
            nonlocal resolutions
            resolutions += 1
            if resolutions == 1:
                await unblock.wait()
            return (_ResolvedAddress(socket.AF_INET, ("93.184.215.14", 443)),)

        for dns_timeout, total_timeout, detail in ((0.05, 5.0, "DNS resolution timed out"), (5.0, 0.05, "timed out")):
            unblock.clear()
            resolutions = 0
            poster = PinnedHttpsJsonPoster(
                dns_timeout=dns_timeout,
                total_timeout=total_timeout,
                max_concurrency=1,
                queue_timeout=0.05,
                resolver=stuck_resolver,
                connector=_connector,
            )
            with pytest.raises(WebhookTransportError, match=detail):
                await poster("https://stuck.example/cb", {})
            await asyncio.sleep(0.1)
            assert poster._semaphore.locked()
            with pytest.raises(CallbackCapacityError):
                await poster("https://next.example/cb", {})
            unblock.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not poster._semaphore.locked()
            assert await poster("https://next.example/cb", {}) == 204

    asyncio.run(exercise())


def test_the_default_resolver_runs_in_a_bounded_pool_and_holds_slots_while_stuck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolver threads come from a pool of ``max_concurrency`` workers and never outnumber the slots."""
    entered = threading.Semaphore(0)
    unblock = threading.Event()
    running = 0
    peak = 0
    lock = threading.Lock()

    def blocking_getaddrinfo(*_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        entered.release()
        try:
            unblock.wait(10)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 443))]
        finally:
            with lock:
                running -= 1

    monkeypatch.setattr(socket, "getaddrinfo", blocking_getaddrinfo)

    async def exercise() -> None:
        poster = PinnedHttpsJsonPoster(dns_timeout=0.05, max_concurrency=2, connector=_connector)
        for index in range(2):
            with pytest.raises(WebhookTransportError, match="DNS resolution timed out"):
                await poster(f"https://stuck{index}.example/cb", {})
        assert poster._executor is not None
        assert poster._executor._max_workers == 2
        attempt = asyncio.create_task(poster("https://later.example/cb", {}))
        await asyncio.sleep(0.1)
        assert not attempt.done()
        assert peak == 2
        unblock.set()
        assert await attempt == 204
        assert peak == 2

    asyncio.run(exercise())


# Strict response framing.


async def _status_of(response: bytes) -> int:
    """Read one canned response through a poster and return its status."""

    async def connector(
        _target: _WebhookTarget, _address: _ResolvedAddress, _timeout: float
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader = asyncio.StreamReader()
        reader.feed_data(response)
        reader.feed_eof()
        return reader, cast("asyncio.StreamWriter", _Writer())

    poster = PinnedHttpsJsonPoster(resolver=_public_resolver, connector=connector)
    return await poster("https://peer.example/cb", {})


@pytest.mark.parametrize(
    "response",
    [
        b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n",
        b"HTTP/1.1 200 \r\nContent-Length: 2\r\n\r\nok",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2;ext=1\r\nok\r\nA\r\n0123456789\r\n0\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\na \r\n0123456789\r\n0\r\n\r\n",
        b"HTTP/1.1 202 Accepted\r\n\r\nclose-delimited",
    ],
)
def test_well_formed_responses_are_read(response: bytes) -> None:
    """Ordinary framings, chunk extensions and hexadecimal chunk sizes are accepted."""
    assert asyncio.run(_status_of(response)) in (200, 202, 204)


@pytest.mark.parametrize(
    ("response", "detail"),
    [
        (b"HTTP/1.1 +20 OK\r\n\r\n", "status line"),
        (b"HTTP/1.1 2000 OK\r\n\r\n", "status line"),
        (b"HTTP/1.1 20 OK\r\n\r\n", "status line"),
        (b"HTTP/1.1 2_0 OK\r\n\r\n", "status line"),
        ("HTTP/1.1 \u0662\u0660\u0660 OK\r\n\r\n".encode(), "status line"),
        (b"HTTP/1.1 200\r\n\r\n", "status line"),
        (b"FTP/1.1 200 OK\r\n\r\n", "status line"),
        (b"HTTP/1.1 200 OK\r\nContent-Length: +2\r\n\r\nok", "Content-Length"),
        (b"HTTP/1.1 200 OK\r\nContent-Length: -0\r\n\r\n", "Content-Length"),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 1_0\r\n\r\n", "Content-Length"),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 0x2\r\n\r\nok", "Content-Length"),
        ("HTTP/1.1 200 OK\r\nContent-Length: \u0662\r\n\r\nok".encode(), "malformed HTTP headers"),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0x2\r\nok\r\n0\r\n\r\n", "chunk size"),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n+2\r\nok\r\n0\r\n\r\n", "chunk size"),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n-0\r\n\r\n", "chunk size"),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2_0\r\nok\r\n0\r\n\r\n", "chunk size"),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n;ext\r\nok\r\n0\r\n\r\n", "chunk size"),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: gzip, chunked\r\n\r\n9\r\ntruncated", "Transfer-Encoding"),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: identity\r\nContent-Length: 2\r\n\r\nok", "Transfer-Encoding"),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: gzip\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n", "framing"),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nTransfer-Encoding: gzip\r\n\r\n0\r\n\r\n", "framing"),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Length: 9\r\n\r\nok", "framing"),
    ],
)
def test_malformed_response_numbers_are_rejected(response: bytes, detail: str) -> None:
    """Status codes, ``Content-Length`` and chunk sizes must be plain digits (hexadecimal for chunks)."""
    with pytest.raises(WebhookTransportError, match=detail):
        asyncio.run(_status_of(response))


# Poster lifetime and bounded closing.


def test_close_shuts_the_owned_resolver_pool_once_and_refuses_later_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``close`` shuts the lazily created pool without waiting, is idempotent, and is terminal."""
    _patch_getaddrinfo(monkeypatch, "93.184.215.14")

    async def exercise() -> None:
        unused = PinnedHttpsJsonPoster(connector=_connector)
        unused.close()
        unused.close()
        assert unused._executor is None

        poster = PinnedHttpsJsonPoster(connector=_connector)
        assert await poster("https://peer.example/cb", {}) == 204
        executor = poster._executor
        assert executor is not None
        shutdowns: list[dict[str, object]] = []
        original = executor.shutdown

        def shutdown(**kwargs: object) -> None:
            shutdowns.append(kwargs)
            original(**kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(executor, "shutdown", shutdown)
        poster.close()
        poster.close()
        assert shutdowns == [{"wait": False, "cancel_futures": True}]
        assert poster._executor is None
        with pytest.raises(WebhookTransportError, match="poster is closed"):
            await poster("https://peer.example/cb", {})
        assert poster._executor is None

    asyncio.run(exercise())


def test_close_fails_a_queued_resolution_as_a_transport_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A resolution still queued in the pool when it closes fails the delivery, not the caller's task."""
    entered = threading.Event()
    unblock = threading.Event()

    def blocking_getaddrinfo(*_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        entered.set()
        unblock.wait(10)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", blocking_getaddrinfo)

    async def exercise() -> None:
        poster = PinnedHttpsJsonPoster(max_concurrency=2, connector=_connector)
        first = asyncio.create_task(poster("https://one.example/cb", {}))
        while not entered.is_set():
            await asyncio.sleep(0.01)
        assert poster._executor is not None
        poster._executor._max_workers = 1  # the second resolution queues behind the first
        second = asyncio.create_task(poster("https://two.example/cb", {}))
        await asyncio.sleep(0.05)
        poster.close()
        with pytest.raises(WebhookTransportError, match="poster is closed"):
            await second
        unblock.set()
        assert await first == 204

    asyncio.run(exercise())


def test_a_stalled_close_after_a_complete_exchange_is_aborted() -> None:
    """A peer that never finishes the close costs at most ``read_timeout`` and keeps the status."""

    class _StalledWriter(_Writer):
        async def wait_closed(self) -> None:
            await asyncio.Event().wait()

    writer = _StalledWriter()

    async def connector(
        _target: _WebhookTarget, _address: _ResolvedAddress, _timeout: float
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        return _no_content_reader(), cast("asyncio.StreamWriter", writer)

    async def exercise() -> None:
        poster = PinnedHttpsJsonPoster(read_timeout=0.05, resolver=_public_resolver, connector=connector)
        assert await poster("https://peer.example/cb", {}) == 204
        assert writer.transport.aborted

    asyncio.run(exercise())


def test_the_total_timeout_bounds_a_send_to_a_peer_that_never_reads_or_closes() -> None:
    """A real socket whose peer never reads is aborted at ``total_timeout``, not closed gracefully.

    A graceful close would wait to flush the unsent request, here for the full
    ``read_timeout``; the abort discards the buffer at once.
    """

    async def exercise() -> None:
        accepted: list[asyncio.StreamWriter] = []

        async def silent_peer(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.transport.pause_reading()
            accepted.append(writer)

        server = await asyncio.start_server(silent_peer, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        dialed: list[asyncio.StreamWriter] = []

        async def connector(
            _target: _WebhookTarget, _address: _ResolvedAddress, _timeout: float
        ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            dialed.append(writer)
            return reader, writer

        poster = PinnedHttpsJsonPoster(
            total_timeout=0.3, read_timeout=60.0, resolver=_public_resolver, connector=connector
        )
        started = time.monotonic()
        with pytest.raises(WebhookTransportError, match="operation timed out"):
            await poster("https://peer.example/cb", {"blob": "x" * (64 * 1024 * 1024)})
        assert time.monotonic() - started < 10
        [writer] = dialed
        assert writer.transport.is_closing()
        assert writer.transport.get_write_buffer_size() == 0
        for peer in accepted:
            peer.transport.abort()
        server.close()
        await server.wait_closed()

    asyncio.run(exercise())


def test_callback_host_canonicalizes_ipv6_literals_and_trailing_dots() -> None:
    assert callback_host("https://[2001:0db8:0000:0000::0001]/a") == "2001:db8::1"
    assert callback_host("https://[2001:db8::1]/b") == "2001:db8::1"
    assert callback_host("https://example.com./a") == "example.com"
    assert callback_host("https://EXAMPLE.COM/b") == "example.com"

    async def exercise() -> None:
        release = asyncio.Event()
        started = asyncio.Event()

        async def held(
            _target: _WebhookTarget, _address: _ResolvedAddress, _timeout: float
        ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            started.set()
            await release.wait()
            return _no_content_reader(), cast("asyncio.StreamWriter", _Writer())

        poster = PinnedHttpsJsonPoster(
            max_concurrency=4,
            max_concurrency_per_host=1,
            queue_timeout=0.05,
            resolver=_public_resolver,
            connector=held,
        )
        first = asyncio.create_task(poster("https://same.example/a", {}))
        await started.wait()
        with pytest.raises(CallbackCapacityError):
            await poster("https://same.example./b", {})
        release.set()
        assert await first == 204

        release.clear()
        started.clear()
        ipv6_poster = PinnedHttpsJsonPoster(
            max_concurrency=4,
            max_concurrency_per_host=1,
            queue_timeout=0.05,
            allow_private_addresses=True,
            resolver=_resolver,
            connector=held,
        )
        first_v6 = asyncio.create_task(ipv6_poster("https://[0:0:0:0:0:0:0:1]/a", {}))
        await started.wait()
        with pytest.raises(CallbackCapacityError):
            await ipv6_poster("https://[::1]/b", {})
        release.set()
        assert await first_v6 == 204

    asyncio.run(exercise())


def test_chunked_response_bounds_trailers_and_chunk_extensions() -> None:
    async def run_with(raw_response: bytes) -> int:
        async def connector(
            _target: _WebhookTarget, _address: _ResolvedAddress, _timeout: float
        ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            reader = asyncio.StreamReader()
            reader.feed_data(raw_response)
            reader.feed_eof()
            return reader, cast("asyncio.StreamWriter", _Writer())

        poster = PinnedHttpsJsonPoster(resolver=_public_resolver, connector=connector)
        return await poster("https://peer.example/cb", {})

    async def exercise() -> None:
        # Valid chunked response with a modest extension and trailer still succeeds.
        ok = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2;ext=1\r\nok\r\n0\r\nX-Trailer: ok\r\n\r\n"
        assert await run_with(ok) == 200

        # Excessive trailers exceed the shared header/trailer byte cap.
        big_trailers = (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n"
            + (b"X-T: " + b"a" * 4000 + b"\r\n") * 20
            + b"\r\n"
        )
        with pytest.raises(WebhookTransportError, match="headers exceeded"):
            await run_with(big_trailers)

        # Repeated chunk extensions exceed the chunk-framing byte cap even with a tiny body.
        big_extensions = (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
            + (b"1;" + b"e" * 4000 + b"\r\nx\r\n") * 20
            + b"0\r\n\r\n"
        )
        with pytest.raises(WebhookTransportError, match="chunk framing exceeded"):
            await run_with(big_extensions)

    asyncio.run(exercise())
