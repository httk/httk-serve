"""The consumer-authentication interface a DSP provider binds its processes to."""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Protocol

from ..jsondata import JsonValue


class AuthenticatedParty(Protocol):
    """The party an ``Authorization`` value authenticates, and until when."""

    @property
    def party(self) -> str:
        """Return the non-empty party identifier, for example an absolute IRI or a URN."""
        ...

    @property
    def expires_at(self) -> datetime | None:
        """Return the aware time from which the party can no longer authenticate, or ``None`` for never.

        The value must be final for the party, not the expiry of one of several
        credentials: the provider records it on each process the party creates.
        """
        ...


class AuthenticationChallenge(Protocol):
    """How to answer a request whose ``Authorization`` authenticates nobody (RFC 6750, Section 3)."""

    @property
    def status_code(self) -> int:
        """Return ``401``, or ``400`` for a malformed request."""
        ...

    @property
    def www_authenticate(self) -> str:
        """Return the ``WWW-Authenticate`` field value, printable ASCII."""
        ...

    @property
    def code(self) -> str:
        """Return the non-empty error code of the DSP error document."""
        ...

    @property
    def reason(self) -> str:
        """Return the non-empty reason of the DSP error document."""
        ...


class ConsumerAuthenticator(Protocol):
    """Authenticate the party behind a DSP request from its ``Authorization`` value.

    DSP leaves the semantics of authorization tokens outside the specification.
    A provider created with an authenticator binds every negotiation, agreement
    and transfer to the party identifier returned here. A request that needs a
    party and authenticates none is answered as :meth:`challenge` says, with
    ``401`` or ``400`` and a ``WWW-Authenticate`` challenge, before anything about
    the addressed process is looked up; an authenticated party that addresses a
    process or agreement that is not its own gets ``404``, as DSP requires of a
    client that is not authorized. The interface is structural: an authenticator
    need not import or subclass anything from :mod:`httk.serve.dsp`. For
    example, :class:`httk.serve.http.AnonymousSessions` is one.
    """

    @property
    def auth(self) -> Mapping[str, JsonValue]:
        """Return the DSP version-discovery ``auth`` object describing the protocol."""
        ...

    def authenticate(self, authorization: str) -> AuthenticatedParty | None:
        """Return the party an ``Authorization`` value authenticates.

        :param authorization: The request's one ``Authorization`` field value.
        :return: The authenticated party, or ``None`` when the value
            authenticates nobody.
        """
        ...

    def challenge(self, authorizations: Sequence[str]) -> AuthenticationChallenge:
        """Return the answer to a request whose ``Authorization`` values authenticate nobody.

        The answer must depend only on the values, never on what the request
        addresses, so that it reveals nothing about any process or agreement.

        :param authorizations: Every ``Authorization`` value of the request, in order.
        :return: The status, challenge, code and reason to answer with.
        """
        ...


__all__ = ["AuthenticatedParty", "AuthenticationChallenge", "ConsumerAuthenticator"]
