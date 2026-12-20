"""Configurable limits of a DSP provider and its applications.

One dict-type structure, :class:`DspLimits`, carries every limit. It is passed
once, as ``DspProvider(..., limits=...)``; the provider resolves it against
:data:`DEFAULT_DSP_LIMITS` and the applications built for it read the result
from :attr:`~httk.serve.dsp.provider.DspProvider.limits`. Omitted keys keep their
defaults, which are generous for DSP traffic: DSP messages are a few kilobytes
and fewer than ten levels deep.
"""

from collections.abc import Mapping
from types import MappingProxyType

from httk.serve.http.limits import HttpLimits


class DspLimits(HttpLimits, total=False):
    """Limits of a DSP provider, extending the shared :class:`~httk.serve.http.limits.HttpLimits`.

    Every key is optional; an omitted key takes its value from
    :data:`DEFAULT_DSP_LIMITS`. Every value must be a positive ``int``.

    ``request_body_bytes``
        Largest accepted request body of the DSP application, in bytes; a larger
        body answers ``413``.
    ``json_depth``
        Deepest accepted nesting of JSON arrays and objects in a DSP request
        body; a deeper document answers ``400``.
    ``identifier_length``
        Most characters of a consumer-supplied identifier (``consumerPid``,
        ``agreementId``). The party identifier an authenticator returns has a
        fixed bound of 4096 characters instead.
    ``url_length``
        Most characters of a consumer-supplied ``callbackAddress``.
    ``callback_concurrency``
        Automatic callbacks the provider's scheduler delivers at once, and
        concurrent callback deliveries of the default callback sender. At most
        half of them (at least one) deliver terminations the provider makes
        on its own.
    ``callback_concurrency_per_host``
        Automatic callbacks the provider's scheduler delivers at once to one
        callback host, and concurrent callback deliveries of the default
        callback sender to one host.
    ``processes_per_party``
        Retained negotiation and transfer processes of one party, in any state,
        terminal and finalized ones included until they are evicted; a request
        creating one more answers ``429 too-many-processes``.
    ``processes``
        Retained negotiation and transfer processes in total; a request
        creating one more answers ``429 too-many-processes``.
    ``pending_callbacks_per_party``
        Automatic callbacks of one party admitted and not yet delivered; a
        request that would schedule one more answers ``429 too-many-callbacks``.
        Separately, the terminations of one expired party's processes pending
        at once.
    ``pending_callbacks``
        Automatic callbacks admitted and not yet delivered in total; a request
        that would schedule one more answers ``429 too-many-callbacks``.
        Separately, the terminations of expired parties' processes pending at
        once. The terminations the provider sends after a failed callback are
        counted with the latter but never refused, and never count against
        the former.
    ``terminal_retention_seconds``
        Seconds a terminated or completed process is retained after it became terminal.
    ``agreement_retention_seconds``
        Seconds a finalized negotiation and its agreement are retained after
        finalization for a party that never expires; for a party that expires,
        they are retained until it has expired. With an ``agreement_store``,
        the agreement of a party that never expires stays valid from the store
        once its negotiation is evicted.
    ``expired_party_grace_seconds``
        Seconds every record of an expired party is retained after its expiry.

    See :meth:`~httk.serve.dsp.provider.DspProvider.evict_records` for the
    exact eviction rules.
    """

    identifier_length: int
    url_length: int
    processes_per_party: int
    processes: int
    pending_callbacks_per_party: int
    pending_callbacks: int
    callback_concurrency: int
    callback_concurrency_per_host: int
    terminal_retention_seconds: int
    agreement_retention_seconds: int
    expired_party_grace_seconds: int


DEFAULT_DSP_LIMITS: Mapping[str, int] = MappingProxyType(
    {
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
        "terminal_retention_seconds": 7 * 24 * 3600,
        "agreement_retention_seconds": 30 * 24 * 3600,
        "expired_party_grace_seconds": 3600,
    }
)
"""Default :class:`DspLimits`.

A 1 MiB request body, JSON nesting depth 64, identifiers of at most 1024 and
callback addresses of at most 2048 characters, 32 concurrent callback
deliveries and 4 per host, 1000 processes per party and 100 000 in total, 16
pending callbacks per party and 1024 in total, 7 days' retention of terminal
processes, 30 days' retention of agreements and a 1 hour grace period for
expired parties.
"""


__all__ = ["DEFAULT_DSP_LIMITS", "DspLimits"]
