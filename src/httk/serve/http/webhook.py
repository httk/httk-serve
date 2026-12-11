"""Hardened outbound HTTPS JSON webhook delivery.

This module is a general-purpose hardened outbound webhook client: strict
HTTPS URL parsing (rejecting userinfo, query, fragment, an empty port, control
characters, and non-ASCII after IDNA, also offered for admission checks as
:func:`check_callback_url`), literal and resolved addresses filtered by an
explicit table of rejected networks (:func:`is_public_unicast_address`), a
connection pinned to a resolved numeric address with TLS SNI carrying the
original logical hostname (a DNS-rebinding defence), a bounded HTTP/1.1
request and response cycle with header-size caps and strictly parsed
Content-Length / chunked / close-delimited body framing, per-address retry,
global and optional per-host concurrency slots, name resolution in a bounded
poster-owned thread pool, and layered connect/read/DNS/total timeouts.

It carries no protocol vocabulary. The Data Space Protocol consumes it through
:mod:`httk.serve.dsp.callbacks`, which retains the DSP-facing spelling of these
names.
"""

import asyncio
import ipaddress
import json
import math
import re
import socket
import ssl
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from httk.serve.jsondata import JsonValue

from .fields import is_field_name

type WebhookSender = Callable[[str, dict[str, JsonValue]], Awaitable[int]]
type _Resolver = Callable[["_WebhookTarget", float], Awaitable[tuple["_ResolvedAddress", ...]]]
type _Connector = Callable[
    ["_WebhookTarget", "_ResolvedAddress", float], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]
]

_HEADER_LIMIT = 65_536

_STATUS_CODE = re.compile(rb"[1-5][0-9]{2}")
_CONTENT_LENGTH = re.compile(r"[0-9]{1,20}")
_CHUNK_SIZE = re.compile(rb"[0-9A-Fa-f]{1,16}")

_REJECTED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = tuple(
    ipaddress.ip_network(network)
    for network in (
        # IPv4: "this network", private, shared, loopback, link-local, protocol
        # assignments, documentation, 6to4 relay anycast, benchmarking,
        # multicast, and reserved (including the limited broadcast address).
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
        # IPv6: unspecified, loopback, IPv4-compatible, IPv4-mapped,
        # IPv4-translated, NAT64 (well-known and local-use), discard-only,
        # IETF protocol assignments (including Teredo), benchmarking, ORCHID,
        # documentation, 6to4, SRv6 SIDs, unique-local, link-local,
        # deprecated site-local, and multicast.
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
    )
)
"""Networks a callback must never reach, independent of the interpreter's ``is_global`` tables."""

_EMBEDDING_NETWORKS: tuple[ipaddress.IPv6Network, ...] = tuple(
    ipaddress.IPv6Network(network) for network in ("::/96", "::ffff:0:0/96", "::ffff:0:0:0/96", "64:ff9b::/96")
)
"""IPv6 prefixes whose last 32 bits carry an IPv4 address."""

_LOCAL_NAT64_NETWORK = ipaddress.IPv6Network("64:ff9b:1::/48")
"""The RFC 8215 local-use NAT64 prefix, whose /48 layout (RFC 6052) splits the IPv4 address around bits 64-71."""


class WebhookTransportError(RuntimeError):
    """Represent an outbound webhook transport or URL-policy failure.

    :param detail: Safe detail suitable for local process-delivery state.
    """

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class CallbackCapacityError(WebhookTransportError):
    """Report that no delivery slot became free within the poster's ``queue_timeout``.

    The delivery was never attempted, so the peer is not at fault.

    :param detail: Safe fixed detail suitable for local process-delivery state.
    """


@dataclass(frozen=True, slots=True)
class _WebhookTarget:
    """Describe a validated webhook URL before network resolution."""

    hostname: str
    port: int
    host_header: str
    request_target: str


@dataclass(frozen=True, slots=True)
class _ResolvedAddress:
    """Describe one public address which DNS returned for a webhook host."""

    family: int
    sockaddr: tuple[str, int] | tuple[str, int, int, int]


def join_url_path(base_url: str, path: str) -> str:
    """Append a fixed absolute path without depending on a trailing slash.

    :param base_url: Base URL from an inbound request.
    :param path: Absolute path beginning with ``/``.
    :return: Complete URL.
    :raises ValueError: If the base or fixed path is malformed.
    """
    if not isinstance(base_url, str) or not base_url:
        raise ValueError("base_url must be a non-empty URL")
    if not isinstance(path, str) or not path.startswith("/") or "//" in path:
        raise ValueError("callback path must be a canonical absolute path")
    return f"{base_url.rstrip('/')}{path}"


def _embedded_ipv4(address: ipaddress.IPv6Address) -> tuple[ipaddress.IPv4Address, ...]:
    """Return the IPv4 addresses an IPv6 address carries by a standard embedding.

    Covers IPv4-compatible, IPv4-mapped, IPv4-translated and well-known-prefix
    NAT64 addresses (the last 32 bits), local-use NAT64 ``64:ff9b:1::/48``
    (the RFC 6052 /48 layout: bits 48 to 63 and 72 to 87, skipping the
    ``u`` octet), 6to4 (bits 16 to 48), and Teredo (server and client). The
    extraction is defence in depth: every one of these prefixes, 6to4's
    ``2002::/16`` and Teredo's ``2001::/32`` included, is itself in the
    rejected table.
    """
    embedded: list[ipaddress.IPv4Address] = []
    value = int(address)
    if any(address in network for network in _EMBEDDING_NETWORKS):
        embedded.append(ipaddress.IPv4Address(value & 0xFFFFFFFF))
    if address in _LOCAL_NAT64_NETWORK:
        embedded.append(ipaddress.IPv4Address((((value >> 64) & 0xFFFF) << 16) | ((value >> 40) & 0xFFFF)))
    if address.sixtofour is not None:
        embedded.append(address.sixtofour)
    if address.teredo is not None:
        embedded.extend(address.teredo)
    return tuple(embedded)


def is_public_unicast_address(address: str) -> bool:
    """Report whether a textual IP address may be the target of an outbound callback.

    The policy is an explicit table of rejected networks rather than the
    interpreter's ``is_global``, so it is the same on every supported Python
    version. Rejected are, for IPv4, ``0.0.0.0/8``, ``10.0.0.0/8``,
    ``100.64.0.0/10``, ``127.0.0.0/8``, ``169.254.0.0/16``, ``172.16.0.0/12``,
    ``192.0.0.0/24``, ``192.0.2.0/24``, ``192.88.99.0/24``, ``192.168.0.0/16``,
    ``198.18.0.0/15``, ``198.51.100.0/24``, ``203.0.113.0/24``, ``224.0.0.0/4``
    and ``240.0.0.0/4``; for IPv6, ``::/128``, ``::1/128``, ``::/96``,
    ``::ffff:0:0/96``, ``::ffff:0:0:0/96``, ``64:ff9b::/96``,
    ``64:ff9b:1::/48``, ``100::/64``, ``2001::/32``, ``2001:2::/48``,
    ``2001:10::/28``, ``2001:20::/28``, ``2001:db8::/32``, ``2002::/16``,
    ``3fff::/20``, ``5f00::/16``, ``fc00::/7``, ``fe80::/10``, ``fec0::/10``
    and ``ff00::/8``. An IPv4 address embedded in an IPv6 address (mapped,
    compatible, translated, NAT64, 6to4 or Teredo) is checked against the table
    too, and a scoped IPv6 address (``%zone``) is rejected.

    :param address: Textual IPv4 or IPv6 address, without brackets or port.
    :return: ``True`` only for a parseable, unscoped address outside every
        rejected network, including any IPv4 address it embeds.
    """
    if not isinstance(address, str):
        return False
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [parsed]
    if isinstance(parsed, ipaddress.IPv6Address):
        if parsed.scope_id is not None:
            return False
        candidates.extend(_embedded_ipv4(parsed))
    return not any(
        candidate.version == network.version and candidate in network
        for candidate in candidates
        for network in _REJECTED_NETWORKS
    )


_REJECTED_ADDRESS = "callback address must not target a private or reserved IP address"


def _public_address(host: str, *, allow_private_addresses: bool = False) -> None:
    """Reject a URL host literal unsuitable for outbound peer webhooks; DNS names pass to resolution."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return
    if not allow_private_addresses and not is_public_unicast_address(host):
        raise WebhookTransportError(_REJECTED_ADDRESS)


def _resolved_address(
    family: int, sockaddr: tuple[Any, ...], *, allow_private_addresses: bool
) -> tuple[str, int] | tuple[str, int, int, int]:
    """Validate one resolved socket address and return the tuple to dial.

    :param family: ``AF_INET`` or ``AF_INET6``.
    :param sockaddr: The resolver's socket address.
    :param allow_private_addresses: Skip the address table when ``True``.
    :return: The pinned socket address.
    :raises WebhookTransportError: If the answer is not a numeric address of
        its family, or the policy rejects it.
    """
    malformed = WebhookTransportError("callback host resolved to a malformed address")
    if not isinstance(sockaddr, tuple) or len(sockaddr) not in (2, 4):
        raise malformed
    host, port = sockaddr[0], sockaddr[1]
    if not isinstance(host, str) or type(port) is not int:
        raise malformed
    try:
        parsed = ipaddress.ip_address(host)
    except ValueError:
        raise malformed from None
    if family == socket.AF_INET and len(sockaddr) == 2 and parsed.version == 4:
        pinned: tuple[str, int] | tuple[str, int, int, int] = (host, port)
        scope = 0
    elif (
        family == socket.AF_INET6
        and len(sockaddr) == 4
        and parsed.version == 6
        and type(sockaddr[2]) is int
        and type(sockaddr[3]) is int
    ):
        pinned = (host, port, sockaddr[2], sockaddr[3])
        scope = sockaddr[3]
    else:
        raise malformed
    if not allow_private_addresses and (scope != 0 or not is_public_unicast_address(host)):
        raise WebhookTransportError(_REJECTED_ADDRESS)
    return pinned


def _usable_addresses(
    answers: list[tuple[Any, ...]], *, allow_private_addresses: bool = False
) -> tuple[_ResolvedAddress, ...]:
    """Validate ``getaddrinfo`` answers into deduplicated pinned stream addresses.

    Answers of another family or socket type are skipped; any other answer
    must be a numeric address the policy accepts, or the whole resolution is
    rejected and nothing is dialed.

    :param answers: ``getaddrinfo`` result tuples.
    :param allow_private_addresses: Skip the address table when ``True``.
    :return: Pinned addresses in resolver order.
    :raises WebhookTransportError: If an answer is malformed or rejected, or none is usable.
    """
    addresses: list[_ResolvedAddress] = []
    seen: set[tuple[int, tuple[str, int] | tuple[str, int, int, int]]] = set()
    for answer in answers:
        if not isinstance(answer, tuple) or len(answer) != 5:
            raise WebhookTransportError("callback host resolved to a malformed address")
        family, socket_type, _protocol, _canonical_name, sockaddr = answer
        if family not in (socket.AF_INET, socket.AF_INET6) or socket_type != socket.SOCK_STREAM:
            continue
        pinned = _ResolvedAddress(
            family, _resolved_address(family, sockaddr, allow_private_addresses=allow_private_addresses)
        )
        identity = (pinned.family, pinned.sockaddr)
        if identity not in seen:
            seen.add(identity)
            addresses.append(pinned)
    if not addresses:
        raise WebhookTransportError("callback host resolved to no usable public addresses")
    return tuple(addresses)


async def _getaddrinfo(target: _WebhookTarget, executor: ThreadPoolExecutor | None) -> list[tuple[Any, ...]]:
    """Resolve a webhook host in ``executor`` (the loop's default when ``None``), without a deadline.

    :param target: Parsed webhook target.
    :param executor: Thread pool running the blocking resolver call.
    :return: The raw ``getaddrinfo`` answers.
    :raises WebhookTransportError: If the host cannot be resolved.
    """
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(
            executor, lambda: socket.getaddrinfo(target.hostname, target.port, type=socket.SOCK_STREAM)
        )
    except (socket.gaierror, UnicodeError) as error:
        raise WebhookTransportError("callback host could not be resolved") from error


def _parse_callback_url(url: str, *, allow_private_addresses: bool = False) -> _WebhookTarget:
    """Validate a webhook URL and retain its logical HTTP host for TLS and Host."""
    if not isinstance(url, str) or any(
        character.isspace() or ord(character) < 32 or 127 <= ord(character) <= 159 or character in '<>"{}|\\^`'
        for character in url
    ):
        raise WebhookTransportError("callback URL is malformed")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as error:
        raise WebhookTransportError("callback URL is malformed") from error
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or "?" in url
        or "#" in url
    ):
        raise WebhookTransportError("callback URL must be an absolute HTTPS URL without userinfo, query, or fragment")
    if parsed.netloc.endswith(":"):
        raise WebhookTransportError("callback URL port must not be empty")
    if port == 0:
        raise WebhookTransportError("callback URL port must be in 1..65535")
    try:
        hostname = parsed.hostname.encode("idna").decode("ascii")
        request_target = (parsed.path or "/").encode("ascii").decode("ascii")
    except UnicodeError as error:
        raise WebhookTransportError("callback URL host and path must be ASCII-compatible") from error
    if ":" in hostname:
        try:
            parsed_ipv6 = ipaddress.IPv6Address(hostname)
        except ValueError as error:
            raise WebhookTransportError("callback URL host is malformed") from error
        if parsed_ipv6.scope_id is not None:
            raise WebhookTransportError("callback URL host is malformed")
    elif any(not (character.isalnum() or character in ".-") for character in hostname):
        raise WebhookTransportError("callback URL host is malformed")
    _public_address(hostname, allow_private_addresses=allow_private_addresses)
    if any(character.isspace() or ord(character) < 32 or 127 <= ord(character) <= 159 for character in request_target):
        raise WebhookTransportError("callback URL path must not contain spaces or control characters")
    port = 443 if port is None else port
    host_header = f"[{hostname}]" if ":" in hostname else hostname
    if port != 443:
        host_header = f"{host_header}:{port}"
    return _WebhookTarget(hostname, port, host_header, request_target)


_NUMERIC_HOST_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*", re.ASCII)
"""A lowercase host label that the C library's ``inet_aton`` may read as part of an IPv4 address."""


def _local_host_name(hostname: str) -> bool:
    """Report whether a lowercase, non-literal URL host names the local host or is a numeric IPv4 shorthand."""
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        return False
    name = hostname.rstrip(".")
    if name == "localhost" or name.endswith(".localhost"):
        return True
    labels = [label for label in name.split(".") if label]
    return all(_NUMERIC_HOST_LABEL.fullmatch(label) for label in labels)


def check_callback_url(url: str, *, allow_private_addresses: bool = False) -> None:
    """Admit a callback URL from untrusted input without resolving its host.

    The check is the parse :class:`PinnedHttpsJsonPoster` applies before each
    delivery, so a URL admitted here is one the poster will attempt: an
    absolute ``https`` URL with no userinfo, no query or fragment (not even an
    empty ``?`` or ``#``), no empty port, a port in ``1..65535``, an
    IDNA-encodable host and an ASCII path without spaces or control
    characters. Unless ``allow_private_addresses`` is set it also refuses a
    host literal in a rejected network (:func:`is_public_unicast_address`),
    ``localhost`` and names below it, and numeric IPv4 shorthands such as
    ``2130706433``, ``0x7f000001`` or ``127.1``. A host name that resolves to a
    rejected address is refused only when the poster resolves it at delivery
    time. The function bounds no length; callers cap untrusted input first.

    :param url: Untrusted callback URL.
    :param allow_private_addresses: Skip the address and local-name policy,
        for loopback test fixtures only.
    :raises WebhookTransportError: If the URL is not admissible; the detail is
        fixed text that never repeats the URL.
    """
    _admitted_target(url, allow_private_addresses=allow_private_addresses)


def _admitted_target(url: str, *, allow_private_addresses: bool) -> _WebhookTarget:
    """Parse a callback URL and apply the local-name policy of :func:`check_callback_url`."""
    target = _parse_callback_url(url, allow_private_addresses=allow_private_addresses)
    if not allow_private_addresses and _local_host_name(target.hostname):
        raise WebhookTransportError("callback URL host names the local host")
    return target


def _host_key(target: _WebhookTarget) -> str:
    """Return the canonical key of a parsed target's host for per-host slots."""
    hostname = target.hostname.lower()
    try:
        return ipaddress.ip_address(hostname).compressed
    except ValueError:
        return hostname.rstrip(".")


def callback_host(url: str) -> str:
    """Return the key under which :class:`PinnedHttpsJsonPoster` counts a URL's host for its per-host slots.

    The key is the canonicalized host: a lowercase IDNA name without trailing
    dots, or a canonicalized IP address literal. Two URLs share per-host slots
    exactly when their keys are equal. A scheduler that keeps its own per-host
    bound, such as the DSP provider's callback scheduler, uses it to count
    hosts the way the poster does. The address policy is not applied.

    :param url: Callback URL.
    :return: The host key.
    :raises WebhookTransportError: If the URL is not one the poster can parse;
        the detail is fixed text that never repeats the URL.
    """
    return _host_key(_parse_callback_url(url, allow_private_addresses=True))


async def _resolve_public_addresses(
    target: _WebhookTarget,
    timeout: float,
    *,
    allow_private_addresses: bool = False,
) -> tuple[_ResolvedAddress, ...]:
    """Resolve and validate webhook addresses while retaining pinned socket tuples."""
    try:
        answers = await asyncio.wait_for(_getaddrinfo(target, None), timeout)
    except TimeoutError as error:
        raise WebhookTransportError("callback DNS resolution timed out") from error
    return _usable_addresses(answers, allow_private_addresses=allow_private_addresses)


async def _open_pinned_connection(
    target: _WebhookTarget,
    address: _ResolvedAddress,
    timeout: float,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect one validated numeric address while retaining logical TLS and HTTP host names."""
    sock = socket.socket(address.family, socket.SOCK_STREAM)
    sock.setblocking(False)
    try:
        await asyncio.wait_for(asyncio.get_running_loop().sock_connect(sock, address.sockaddr), timeout)
        return await asyncio.wait_for(
            asyncio.open_connection(
                sock=sock,
                ssl=ssl.create_default_context(),
                server_hostname=target.hostname,
                ssl_handshake_timeout=timeout,
            ),
            timeout,
        )
    except TimeoutError as error:
        sock.close()
        raise WebhookTransportError("callback connection timed out") from error
    except (OSError, ssl.SSLError) as error:
        sock.close()
        raise WebhookTransportError(f"callback connection failed: {error.__class__.__name__}") from error


async def _validate_callback_url(url: str) -> None:
    """Require HTTPS and public literal and resolved webhook addresses.

    :param url: Complete webhook URL to validate without sending a request.
    :raises WebhookTransportError: If URL or DNS policy checks fail.
    """
    target = _admitted_target(url, allow_private_addresses=False)
    await _resolve_public_addresses(target, 5.0)


@dataclass(slots=True)
class _HostSlot:
    """The per-host slots of one callback host and how many deliveries hold or await them."""

    semaphore: asyncio.Semaphore
    users: int = 0


class _CapacityHold:
    """The capacity slots one delivery holds, released exactly once.

    :param release: Callback returning the slots to the poster.
    """

    __slots__ = ("_release", "_released", "deferred")

    def __init__(self, release: Callable[[], None]) -> None:
        self._release = release
        self._released = False
        self.deferred = False

    def release(self) -> None:
        """Return the slots unless they were already returned."""
        if not self._released:
            self._released = True
            self._release()

    def release_when_done(self, future: asyncio.Future[Any]) -> None:
        """Keep the slots until ``future`` completes, whenever that is, then return them."""
        self.deferred = True
        future.add_done_callback(self._release_after)

    def _release_after(self, future: asyncio.Future[Any]) -> None:
        if not future.cancelled():
            future.exception()  # Retrieved, so an abandoned failure is not reported as unhandled.
        self.release()


class PinnedHttpsJsonPoster:
    """Send one HTTPS JSON POST through a validated, pinned socket.

    DNS resolution occurs inside the concurrency cap and produces the exact
    numeric socket address dialed for the request. TLS SNI and the HTTP
    ``Host`` header retain the original DNS hostname. The stdlib transport does
    not consult proxy or environment settings; redirects are not implemented.
    Both DNS and the complete operation have finite deadlines.

    A delivery first waits for a per-host slot (when
    ``max_concurrency_per_host`` is set; hosts are keyed by
    :func:`~httk.serve.http.webhook.callback_host`) and then for one of ``max_concurrency``
    global slots. That wait does not count against ``total_timeout``, which
    starts once the slots are held; it is bounded only by ``queue_timeout``.
    Per-host slot entries exist only while a delivery holds or awaits them.

    URL host literals and every resolved address must pass
    :func:`is_public_unicast_address`, and the URL host must pass the
    local-name check of :func:`check_callback_url`, unless
    ``allow_private_addresses`` is set. Name resolution runs in a pool of ``max_concurrency`` threads owned by
    the poster. A resolution that overruns its deadline keeps its slots until
    its thread actually returns, so stalled resolver threads never exceed the
    slot count; the same holds for a ``resolver`` seam, which is never
    cancelled. The pool is created on first use and lives as long as the
    poster; an owner that discards a poster calls :meth:`close`, for example
    from its application's shutdown, so the pool's idle threads end.

    :param connect_timeout: Maximum seconds for TCP connect and TLS handshake.
    :param read_timeout: Maximum seconds for reading a complete response body.
    :param dns_timeout: Maximum seconds for DNS resolution.
    :param total_timeout: Maximum seconds from the start of resolution, once
        the slots are held, through response completion.
    :param response_body_limit: Maximum response bytes consumed before rejection.
    :param max_concurrency: Maximum simultaneous resolution and send operations,
        and the size of the resolver thread pool.
    :param max_concurrency_per_host: Maximum simultaneous operations to one
        callback host, or ``None`` for no per-host bound.
    :param queue_timeout: Maximum seconds to wait for the slots, after which
        :class:`CallbackCapacityError` is raised; ``None`` waits indefinitely.
    :param allow_private_addresses: Skip the address policy when ``True``; the
        default rejects private, reserved and other non-public targets.
    :param resolver: Optional test seam that resolves public pinned addresses.
    :param connector: Optional test seam that dials a supplied pinned address.
    :raises ValueError: If a timeout is not positive and finite, or a limit is
        out of range.
    :raises TypeError: If ``allow_private_addresses`` is not a boolean.
    """

    def __init__(
        self,
        *,
        connect_timeout: float = 5.0,
        read_timeout: float = 10.0,
        dns_timeout: float = 5.0,
        total_timeout: float = 20.0,
        response_body_limit: int = 65_536,
        max_concurrency: int = 8,
        max_concurrency_per_host: int | None = None,
        queue_timeout: float | None = None,
        allow_private_addresses: bool = False,
        resolver: _Resolver | None = None,
        connector: _Connector | None = None,
    ) -> None:
        for timeout in (connect_timeout, read_timeout, dns_timeout, total_timeout):
            if (
                isinstance(timeout, bool)
                or not isinstance(timeout, int | float)
                or not math.isfinite(timeout)
                or timeout <= 0
            ):
                raise ValueError("callback timeouts must be positive and finite")
        if isinstance(response_body_limit, bool) or not isinstance(response_body_limit, int) or response_body_limit < 0:
            raise ValueError("response_body_limit must be non-negative")
        if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int) or max_concurrency < 1:
            raise ValueError("max_concurrency must be at least one")
        if not isinstance(allow_private_addresses, bool):
            raise TypeError("allow_private_addresses must be a boolean")
        if max_concurrency_per_host is not None and (
            isinstance(max_concurrency_per_host, bool)
            or not isinstance(max_concurrency_per_host, int)
            or max_concurrency_per_host < 1
        ):
            raise ValueError("max_concurrency_per_host must be None or an integer of at least one")
        if queue_timeout is not None and (
            isinstance(queue_timeout, bool)
            or not isinstance(queue_timeout, int | float)
            or not math.isfinite(queue_timeout)
            or queue_timeout <= 0
        ):
            raise ValueError("queue_timeout must be None or a positive finite number of seconds")
        self._connect_timeout = connect_timeout
        self._read_timeout = read_timeout
        self._dns_timeout = dns_timeout
        self._total_timeout = total_timeout
        self._response_body_limit = response_body_limit
        self._max_concurrency = max_concurrency
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._max_concurrency_per_host = max_concurrency_per_host
        self._host_slots: dict[str, _HostSlot] = {}
        self._queue_timeout = queue_timeout
        self._allow_private_addresses = allow_private_addresses
        self._executor: ThreadPoolExecutor | None = None
        self._closed = False
        self._resolver: _Resolver = self._resolve_in_pool if resolver is None else resolver
        self._connector = _open_pinned_connection if connector is None else connector

    async def __call__(self, url: str, document: dict[str, JsonValue]) -> int:
        """POST a JSON document and return its HTTP status code.

        :param url: Complete webhook URL.
        :param document: Plain JSON message document.
        :return: Peer HTTP response status code.
        :raises CallbackCapacityError: If ``queue_timeout`` passes before the slots are free.
        :raises WebhookTransportError: If URL policy, transport, or response-size checks fail.
        """
        target = _admitted_target(url, allow_private_addresses=self._allow_private_addresses)
        payload = json.dumps(document, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
        hold = await self._acquire(_host_key(target))
        try:
            async with asyncio.timeout(self._total_timeout):
                return await self._send(target, payload, hold)
        except WebhookTransportError:
            raise
        except TimeoutError as error:
            raise WebhookTransportError("callback operation timed out") from error
        except (OSError, ssl.SSLError) as error:
            raise WebhookTransportError(f"callback transport failed: {error.__class__.__name__}") from error
        finally:
            if not hold.deferred:
                hold.release()

    def close(self) -> None:
        """Shut down the resolver thread pool, if this poster created one.

        Queued resolutions are cancelled and running resolver threads are not
        awaited. Afterwards, a delivery that would resolve through the pool
        fails with :class:`WebhookTransportError`; a ``resolver`` seam is not
        affected. Calling it again does nothing.
        """
        self._closed = True
        executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    async def _acquire(self, host: str) -> _CapacityHold:
        """Wait for the host's slot, when bounded, and then a global slot.

        :param host: Lowercase IDNA host name or address literal.
        :return: The hold that returns both slots.
        :raises CallbackCapacityError: If ``queue_timeout`` passes first.
        """
        slot: _HostSlot | None = None
        if self._max_concurrency_per_host is not None:
            slot = self._host_slots.get(host)
            if slot is None:
                slot = self._host_slots[host] = _HostSlot(asyncio.Semaphore(self._max_concurrency_per_host))
            slot.users += 1
        held_host = held_global = False
        try:
            async with asyncio.timeout(self._queue_timeout):
                if slot is not None:
                    await slot.semaphore.acquire()
                    held_host = True
                await self._semaphore.acquire()
                held_global = True
        except TimeoutError:
            raise CallbackCapacityError("callback delivery timed out waiting for capacity") from None
        finally:
            if not held_global:
                if slot is not None and held_host:
                    slot.semaphore.release()
                self._leave_host(host, slot)
        return _CapacityHold(lambda: self._release(host, slot))

    def _release(self, host: str, slot: _HostSlot | None) -> None:
        """Return a global slot and the host's slot, if any."""
        self._semaphore.release()
        if slot is not None:
            slot.semaphore.release()
            self._leave_host(host, slot)

    def _leave_host(self, host: str, slot: _HostSlot | None) -> None:
        """Forget a host's slot entry once no delivery holds or awaits it."""
        if slot is None:
            return
        slot.users -= 1
        if slot.users == 0 and self._host_slots.get(host) is slot:
            del self._host_slots[host]

    async def _resolve_in_pool(self, target: _WebhookTarget, _timeout: float) -> tuple[_ResolvedAddress, ...]:
        """Resolve in the poster's own thread pool, which is created on first use.

        The caller applies the deadline without cancelling this coroutine, so it
        completes only when the resolver thread returns.
        """
        if self._closed:
            raise WebhookTransportError("callback poster is closed")
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=self._max_concurrency, thread_name_prefix="httk-webhook-resolver"
            )
        answers = await _getaddrinfo(target, self._executor)
        return _usable_addresses(answers, allow_private_addresses=self._allow_private_addresses)

    async def _send(self, target: _WebhookTarget, payload: bytes, hold: _CapacityHold) -> int:
        """Resolve, dial a validated address, write one request, and read its bounded response.

        A resolution still running at its deadline, or when the total deadline
        cancels this coroutine, is not cancelled: ``hold`` keeps the slots until
        it completes.
        """
        resolution = asyncio.ensure_future(self._resolver(target, self._dns_timeout))
        try:
            done, _pending = await asyncio.wait((resolution,), timeout=self._dns_timeout)
        except BaseException:
            hold.release_when_done(resolution)
            raise
        if not done:
            hold.release_when_done(resolution)
            raise WebhookTransportError("callback DNS resolution timed out")
        if resolution.cancelled():
            raise WebhookTransportError("callback poster is closed")
        addresses = resolution.result()
        last_error: WebhookTransportError | None = None
        for address in addresses:
            try:
                reader, writer = await self._connector(target, address, self._connect_timeout)
            except WebhookTransportError as error:
                last_error = error
                continue
            completed = False
            try:
                writer.write(self._request_bytes(target, payload))
                await writer.drain()
                status = await self._read_response(reader)
                completed = True
                return status
            finally:
                if completed:
                    await self._close(writer)
                else:
                    writer.transport.abort()
        if last_error is None:
            raise WebhookTransportError("callback connection failed")
        raise last_error

    async def _close(self, writer: asyncio.StreamWriter) -> None:
        """Close a connection after a complete exchange, aborting it if the close stalls.

        A failed or cancelled exchange aborts the transport instead, without
        waiting, so ``total_timeout`` bounds the whole send.
        """
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), self._read_timeout)
        except asyncio.CancelledError:
            writer.transport.abort()
            raise
        except Exception:
            writer.transport.abort()

    @staticmethod
    def _request_bytes(target: _WebhookTarget, payload: bytes) -> bytes:
        """Build a simple HTTP/1.1 request using the original logical host."""
        try:
            headers = (
                f"POST {target.request_target} HTTP/1.1\r\n"
                f"Host: {target.host_header}\r\n"
                "Content-Type: application/json\r\n"
                "Accept: application/json\r\n"
                "Connection: close\r\n"
                f"Content-Length: {len(payload)}\r\n\r\n"
            ).encode("ascii")
        except UnicodeError as error:
            raise WebhookTransportError("callback request target cannot be encoded") from error
        return headers + payload

    @staticmethod
    def _parse_header_line(line: bytes) -> tuple[str, str]:
        """Validate one CRLF-terminated HTTP/1.1 header or trailer field line."""
        try:
            name, value = line[:-2].decode("ascii").split(":", 1)
        except (UnicodeDecodeError, ValueError) as error:
            raise WebhookTransportError("callback returned malformed HTTP headers") from error
        if not is_field_name(name) or any(
            (ord(character) < 32 and character != "\t") or ord(character) == 127 for character in value
        ):
            raise WebhookTransportError("callback returned malformed HTTP headers")
        return name.lower(), value.strip(" \t")

    async def _read_response(self, reader: asyncio.StreamReader) -> int:
        """Read one bounded HTTP/1.1 response without allowing a body to grow unbounded.

        Informational ``1xx`` responses before the final one (``100 Continue``,
        ``103 Early Hints``) are read and skipped; their status lines and
        headers count against the same header budget. ``101``, and framing
        fields on an informational response, are refused.
        """
        header_bytes = 0
        while True:
            status_line = await self._readline(reader)
            header_bytes += len(status_line)
            parts = status_line[:-2].split(b" ", 2)
            if len(parts) != 3 or not parts[0].startswith(b"HTTP/") or _STATUS_CODE.fullmatch(parts[1]) is None:
                raise WebhookTransportError("callback returned an invalid HTTP status line")
            status = int(parts[1])
            if status == 101:
                raise WebhookTransportError("callback returned an invalid HTTP status line")
            headers: dict[str, str] = {}
            while True:
                line = await self._readline(reader)
                header_bytes += len(line)
                if header_bytes > _HEADER_LIMIT:
                    raise WebhookTransportError("callback response headers exceeded the configured limit")
                if line == b"\r\n":
                    break
                name, cleaned = self._parse_header_line(line)
                if name in headers and name in {"content-length", "transfer-encoding"}:
                    raise WebhookTransportError("callback returned repeated framing headers")
                headers[name] = cleaned
            if status >= 200:
                break
            if "content-length" in headers or "transfer-encoding" in headers:
                # An informational response has no body, so framing fields on one are malformed.
                raise WebhookTransportError("callback returned conflicting framing headers")
        if "transfer-encoding" in headers:
            # Only a lone chunked coding has bounded framing the poster can read.
            if headers["transfer-encoding"].lower() != "chunked":
                raise WebhookTransportError("callback returned an unsupported Transfer-Encoding")
            if "content-length" in headers or status in {204, 304}:
                raise WebhookTransportError("callback returned conflicting framing headers")
            await self._read_chunked_body(reader, header_bytes=header_bytes)
        elif "content-length" in headers:
            if _CONTENT_LENGTH.fullmatch(headers["content-length"]) is None:
                raise WebhookTransportError("callback returned an invalid Content-Length")
            size = int(headers["content-length"])
            if status == 204 and size != 0:
                raise WebhookTransportError("callback returned an invalid Content-Length")
            if status not in {204, 304}:
                if size > self._response_body_limit:
                    raise WebhookTransportError("callback response body exceeded the configured limit")
                await self._readexactly(reader, size)
        elif status not in {204, 304}:
            await self._read_to_eof(reader)
        return status

    async def _read_chunked_body(self, reader: asyncio.StreamReader, *, header_bytes: int = 0) -> None:
        """Read a chunked response while applying decoded-body, chunk-framing, and trailer limits."""
        received = 0
        framing_bytes = 0
        while True:
            line = await self._readline(reader)
            framing_bytes += len(line)
            if framing_bytes > _HEADER_LIMIT:
                raise WebhookTransportError("callback response chunk framing exceeded the configured limit")
            size_part, *extension = line[:-2].split(b";", 1)
            if extension and any((byte < 32 and byte != 9) or byte == 127 for byte in extension[0]):
                raise WebhookTransportError("callback returned malformed chunk framing")
            size_text = size_part.strip(b" \t")
            if _CHUNK_SIZE.fullmatch(size_text) is None:
                raise WebhookTransportError("callback returned an invalid chunk size")
            size = int(size_text, 16)
            if size == 0:
                trailer_bytes = header_bytes
                while True:
                    trailer = await self._readline(reader)
                    trailer_bytes += len(trailer)
                    if trailer_bytes > _HEADER_LIMIT:
                        raise WebhookTransportError("callback response headers exceeded the configured limit")
                    if trailer == b"\r\n":
                        return
                    self._parse_header_line(trailer)
            received += size
            if received > self._response_body_limit:
                raise WebhookTransportError("callback response body exceeded the configured limit")
            await self._readexactly(reader, size)
            framing_bytes += 2
            if framing_bytes > _HEADER_LIMIT:
                raise WebhookTransportError("callback response chunk framing exceeded the configured limit")
            if await self._readexactly(reader, 2) != b"\r\n":
                raise WebhookTransportError("callback returned malformed chunk framing")

    async def _read_to_eof(self, reader: asyncio.StreamReader) -> None:
        """Read an unknown-length, connection-close body within the configured limit."""
        received = 0
        while True:
            chunk = await self._read(reader, min(8_192, self._response_body_limit - received + 1))
            if not chunk:
                return
            received += len(chunk)
            if received > self._response_body_limit:
                raise WebhookTransportError("callback response body exceeded the configured limit")

    async def _readline(self, reader: asyncio.StreamReader) -> bytes:
        """Read one bounded CRLF line under the read deadline."""
        try:
            line = await asyncio.wait_for(reader.readline(), self._read_timeout)
        except TimeoutError as error:
            raise WebhookTransportError("callback response read timed out") from error
        except (ValueError, asyncio.LimitOverrunError) as error:
            raise WebhookTransportError("callback response line exceeded the configured limit") from error
        if not line or not line.endswith(b"\r\n"):
            raise WebhookTransportError("callback response ended unexpectedly")
        if len(line) > _HEADER_LIMIT:
            raise WebhookTransportError("callback response headers exceeded the configured limit")
        return line

    async def _readexactly(self, reader: asyncio.StreamReader, size: int) -> bytes:
        """Read an exact response segment under the read deadline."""
        try:
            return await asyncio.wait_for(reader.readexactly(size), self._read_timeout)
        except (TimeoutError, asyncio.IncompleteReadError) as error:
            raise WebhookTransportError("callback response ended unexpectedly") from error

    async def _read(self, reader: asyncio.StreamReader, size: int) -> bytes:
        """Read one response segment under the read deadline."""
        try:
            return await asyncio.wait_for(reader.read(size), self._read_timeout)
        except TimeoutError as error:
            raise WebhookTransportError("callback response read timed out") from error


async def deliver_with_retries(
    sender: WebhookSender,
    url: str,
    document: dict[str, JsonValue],
    *,
    attempts: int = 2,
) -> None:
    """Deliver a document through a sender at most ``attempts`` times, requiring a 2xx status.

    A ``CallbackCapacityError`` ends delivery at once and propagates
    unchanged: the sender's own capacity is exhausted, so retrying would only
    queue again. Once every attempt has failed, the last failure is raised; a
    ``WebhookTransportError`` from the sender is re-raised as the same object.

    :param sender: Awaitable sender returning a peer HTTP status code.
    :param url: Complete webhook URL passed to the sender.
    :param document: Plain JSON message document passed to the sender.
    :param attempts: Maximum number of delivery attempts before failing.
    :raises CallbackCapacityError: If the sender found no delivery capacity in time.
    :raises WebhookTransportError: If no attempt yields a 2xx acknowledgement.
    """
    failure = WebhookTransportError("callback delivery was not attempted")
    for _attempt in range(attempts):
        try:
            status = await sender(url, document)
        except CallbackCapacityError:
            raise
        except WebhookTransportError as error:
            failure = error
            continue
        except Exception as error:
            failure = WebhookTransportError(f"callback transport failed: {error.__class__.__name__}")
            continue
        if isinstance(status, bool) or not isinstance(status, int):
            failure = WebhookTransportError("callback sender did not return an HTTP status code")
            continue
        if 200 <= status < 300:
            return
        failure = WebhookTransportError(f"callback returned HTTP {status}")
    raise failure


__all__ = [
    "CallbackCapacityError",
    "PinnedHttpsJsonPoster",
    "WebhookSender",
    "WebhookTransportError",
    "callback_host",
    "check_callback_url",
    "deliver_with_retries",
    "is_public_unicast_address",
    "join_url_path",
]
