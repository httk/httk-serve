# Outbound webhooks

`httk.serve.http.webhook` posts a JSON document to a URL a peer supplied, such
as a protocol callback address. `PinnedHttpsJsonPoster` is a hardened sender
and `deliver_with_retries` retries it until a `2xx` answer:

```python
from httk.serve.http import PinnedHttpsJsonPoster, deliver_with_retries

poster = PinnedHttpsJsonPoster(max_concurrency=32, max_concurrency_per_host=4)
await deliver_with_retries(poster, "https://consumer.example/callback", {"type": "Event"})
```

Only HTTPS URLs without userinfo, query or fragment (not even an empty `?` or
`#`) or an empty port are accepted. The poster resolves the host itself, dials the exact numeric address it validated (TLS
and `Host` keep the original name, a DNS-rebinding defence), ignores proxy
settings, follows no redirects, and bounds the response's headers and body.

## Admitting a callback URL

A protocol that stores a peer-supplied callback URL should refuse an unusable
one when it is supplied, not when the first delivery fails.
`check_callback_url(url, *, allow_private_addresses=False)` applies the
poster's own parse without resolving anything, and, unless
`allow_private_addresses`, also refuses `localhost`, names below it and
numeric IPv4 shorthands that C resolvers read as addresses (`2130706433`,
`0x7f000001`, `127.1`). It raises `WebhookTransportError` with fixed text that
never repeats the URL, and bounds no length, so cap untrusted input first:

```python
from httk.serve.http import WebhookTransportError, check_callback_url

if len(url) > 2048:
    raise ValueError("callback URL is too long")
try:
    check_callback_url(url)
except WebhookTransportError:
    raise ValueError("callback URL is not admissible") from None
```

A host name that resolves to a rejected address passes admission and is
refused by the poster at delivery time. The poster applies the same local-name
check to every delivery, so a URL given to it directly is held to the same
rules.

## Address policy

The URL's host literal and every resolved address must pass
`is_public_unicast_address`. It is an explicit table of rejected networks, the
same on every Python version, rather than `ipaddress`'s `is_global`:

- IPv4: `0.0.0.0/8`, `10.0.0.0/8`, `100.64.0.0/10`, `127.0.0.0/8`,
  `169.254.0.0/16`, `172.16.0.0/12`, `192.0.0.0/24`, `192.0.2.0/24`,
  `192.88.99.0/24`, `192.168.0.0/16`, `198.18.0.0/15`, `198.51.100.0/24`,
  `203.0.113.0/24`, `224.0.0.0/4` and `240.0.0.0/4` (which includes
  `255.255.255.255`);
- IPv6: `::/128`, `::1/128`, `::/96`, `::ffff:0:0/96`, `::ffff:0:0:0/96`,
  `64:ff9b::/96`, `64:ff9b:1::/48`, `100::/64`, `2001::/32`, `2001:2::/48`,
  `2001:10::/28`, `2001:20::/28`, `2001:db8::/32`, `2002::/16`, `3fff::/20`,
  `5f00::/16`, `fc00::/7`, `fe80::/10`, `fec0::/10` and `ff00::/8`.

An IPv4 address embedded in an IPv6 address (IPv4-mapped, -compatible and
-translated, NAT64, 6to4 and Teredo) is checked against the IPv4 rows as well,
and a scoped IPv6 address (`%zone`) is rejected. A resolution containing any
rejected or non-numeric answer is refused as a whole, before anything is
dialed. `allow_private_addresses=True` skips the table, for tests and closed
networks; answers must still be numeric addresses of their family.

## Capacity and timeouts

A delivery waits first for a per-host slot, when `max_concurrency_per_host`
is set (hosts are keyed by `callback_host(url)`: the lowercase IDNA name
without trailing dots, or the canonical compressed address literal, so that
`Example.org.` and `example.org`, or two spellings of one IPv6 address, share
slots and a scheduler in front of the poster can count hosts the same way), and then for one of `max_concurrency` global
slots. Per-host entries exist only
while a delivery holds or awaits them. The wait does not count against
`total_timeout`, which starts once the slots are held: a slow host does not
make the deliveries queued behind it fail. With `queue_timeout=None`, the
default, a delivery waits for as long as it takes; with a number of seconds, it
raises `CallbackCapacityError`, a `WebhookTransportError`, without attempting
delivery. `deliver_with_retries` does not retry it: the error propagates
unchanged after the first attempt, because the poster's own capacity, not the
peer, is the bottleneck. Other failures are retried, and the last one is
raised; a `WebhookTransportError` from the sender is re-raised as that same
object.

Name resolution runs in a pool of `max_concurrency` threads owned by the
poster. A resolution that overruns `dns_timeout` or `total_timeout` fails the
delivery but keeps its slots until the resolver thread actually returns, so
stalled resolver threads never outnumber the slots. The pool is created on
first use and lives as long as the poster. An application that discards a
poster calls `poster.close()`, typically from its shutdown hook: it shuts the
pool down without waiting for running resolver threads and cancels queued
resolutions, and later deliveries through the poster fail. Calling it again
does nothing.

A delivery that fails or overruns `total_timeout` aborts its connection
instead of closing it gracefully, so a peer that stops reading cannot hold the
delivery past its deadline. After a complete exchange the connection is closed
normally, and aborted if that close takes longer than `read_timeout`.

The status code, `Content-Length` and chunk sizes of the peer's response are
parsed strictly: a three-digit status from `100` to `599`, digits only for
`Content-Length`, hexadecimal digits for chunk sizes, and header lines with no
whitespace before the colon, no obsolete line folding and no control
characters. Informational responses (`100 Continue`, `103 Early Hints`) before
the final one are skipped; `101` and a stream that ends after them are
refused, as is a `Content-Length` or `Transfer-Encoding` field on an
informational response. Only a lone `chunked` transfer coding is read; any
other `Transfer-Encoding` value, a repeated `Transfer-Encoding` or
`Content-Length` field, both together, a `Transfer-Encoding` on a `204` or
`304`, and a nonzero `Content-Length` on a `204` are refused. The body of a
`204` or `304` is never waited for. The status lines and headers of all responses, and
any chunked trailers, share one 64 KiB
budget, and the chunk-size lines (extensions included) and chunk delimiters of
a chunked body have another.
