"""Adapt the bundled DSP OpenAPI contract through the public OpenAPI adapter."""

import asyncio
import logging
import re
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from types import MethodType
from typing import Any

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from httk.serve.http import ServeApp
from httk.serve.http._routing import _RejectControlCharacters
from httk.serve.http.identifiers import is_json_encodable_text, is_visible_ascii_identifier
from httk.serve.http.limits import HttpLimits
from httk.serve.http.openapi import (
    OpenAPIRequest,
    OpenAPIRequestError,
    OpenAPIResponse,
    OperationBinding,
    OperationContext,
    create_openapi_app,
    operation,
)

from .authentication import ConsumerAuthenticator
from .catalogue import DCAT_MEDIA_TYPE, DCAT_PROFILE, DspCatalogueRepresentation
from .config import DSP_VERSION
from .errors import (
    ProcessKind,
    _AuthorizationExpired,
    _has_control_character,
    _RetryAfter,
    authentication_failed,
    classify_route,
    process_error_document,
    process_not_found,
    route_path,
)
from .models import DspProtocolError, ErrorKind, error_document
from .provider import DspProvider, _AutomaticBatch
from .validation import dsp_contract

_LOGGER = logging.getLogger(__name__)

_PROCESS = ("consumer",)
_CREATION = ("_automatic_batch", "consumer", "consumer_expires_at")

_RETRY_AFTER_SECONDS = 30
"""``Retry-After`` value, in seconds, of a ``429`` that carries none of its own (see ``_RetryAfter``)."""

_OPERATIONS: Mapping[str, OperationBinding] = {
    "version_discovery": operation(DspProvider.version_document),
    "dataset_request": operation(DspProvider.dsp_dataset, aliases={"id": "dataset_id"}),
    "negotiation_state": operation(DspProvider.get_negotiation, extras=_PROCESS),
    "negotiation_request": operation(DspProvider.request_negotiation, aliases={"body": "message"}, extras=_CREATION),
    "negotiation_counter_request": operation(DspProvider.counter_request, aliases={"body": "message"}, extras=_PROCESS),
    "negotiation_event": operation(DspProvider.negotiation_event, aliases={"body": "message"}, extras=_PROCESS),
    "agreement_verification": operation(
        DspProvider.verify_agreement, aliases={"body": "message"}, extras=("_automatic_batch", "consumer")
    ),
    "negotiation_termination": operation(
        DspProvider.receive_negotiation_termination, aliases={"body": "message"}, extras=_PROCESS
    ),
    "transfer_state": operation(DspProvider.get_transfer, extras=_PROCESS),
    "transfer_request": operation(DspProvider.request_transfer, aliases={"body": "message"}, extras=_CREATION),
    "transfer_start": operation(DspProvider.resume_transfer, aliases={"body": "message"}, extras=_PROCESS),
    "transfer_suspension": operation(
        DspProvider.receive_transfer_suspension, aliases={"body": "message"}, extras=_PROCESS
    ),
    "transfer_completion": operation(
        DspProvider.receive_transfer_completion, aliases={"body": "message"}, extras=_PROCESS
    ),
    "transfer_termination": operation(
        DspProvider.receive_transfer_termination, aliases={"body": "message"}, extras=_PROCESS
    ),
}


def _catalog_request(
    provider: DspProvider,
    request: dict[str, object],
    representation: DspCatalogueRepresentation,
    page: str | None = None,
    snapshot: str | None = None,
) -> OpenAPIResponse:
    """Answer a catalogue request with one page and its ``ETag`` and ``Link`` headers."""
    document, headers = provider.catalogue(request, representation, page=page, snapshot=snapshot)
    return OpenAPIResponse(body=document, headers=headers)


def _error_kind(operation_id: str) -> ErrorKind:
    """Classify an operation for its official DSP error document.

    ``negotiation_*`` and ``agreement_*`` operations are ``"negotiation"``,
    ``transfer_*`` operations are ``"transfer"``, and every other operation,
    including ``version_discovery`` and the catalogue requests, is ``"catalog"``.
    """
    if operation_id.startswith("transfer_"):
        return "transfer"
    if operation_id.startswith(("negotiation_", "agreement_")):
        return "negotiation"
    return "catalog"


def _schema_error(operation_id: str, detail: str, status: int = 400) -> DspProtocolError:
    """Convert adapter validation errors into official protocol error objects.

    The adapter's status is ``413`` for a body over its size limit and ``400``
    otherwise; both are declared on every operation with a request body. Its
    ``detail`` is fixed server text, and nothing of the request is carried over.
    """
    kind = _error_kind(operation_id)
    if status == 413:
        return DspProtocolError(kind, 413, detail, code="invalid-message")
    return DspProtocolError(kind, 400, detail, code="invalid-message")


def _own_process() -> tuple[str, str]:
    """Return the stored identifiers of the process the gate resolved for its own party, or empty ones."""
    consumer = _CONSUMER.get()
    if consumer is None or consumer.process is None:
        return "", ""
    return consumer.process


def _complete_error_document(error: DspProtocolError) -> dict[str, Any]:
    """Serialize an error, holding in a process area no process identifier but the party's own.

    ``providerPid`` and ``consumerPid`` are the values stored on the process the
    gate resolved as the authenticated party's own, or ``""``: an identifier the
    error carries that is not that process's, such as the empty ones of the
    uniform not-found error, becomes ``""``, so nothing taken from the request
    is ever echoed.
    """
    document = error.as_document()
    if error.kind in {"negotiation", "transfer"}:
        for field_name, own in zip(("providerPid", "consumerPid"), _own_process(), strict=True):
            value = document.get(field_name)
            document[field_name] = own if value is None or value == own else ""
    return document


@asynccontextmanager
async def _scope(provider: DspProvider, request: OpenAPIRequest):
    """Supply per-request DSP inputs and defer automatic callbacks past a clean response.

    Negotiation and transfer operations receive the party the gate
    authenticated, and the creation operations also its expiry; without one
    they answer with the uniform not-found error.
    """
    extras: dict[str, object] = {}
    kind = _error_kind(request.operation.operation_id)
    if kind != "catalog":
        consumer = _CONSUMER.get()
        if consumer is None:
            raise process_not_found(kind)
        extras["consumer"] = consumer.party
        extras["consumer_expires_at"] = consumer.expires_at
    batch = provider.automatic_batch()
    extras["_automatic_batch"] = batch
    consumer = _CONSUMER.get()
    if consumer is not None:
        # The gate gives back the admissions of callbacks whose response is never sent.
        consumer.batches.append(batch)
    context = OperationContext(extras=extras)
    if request.operation.operation_id == "catalog_request":
        representation = provider.select_catalogue_representation(request.header("accept"))
        context.extras["representation"] = representation
        context.media_type = representation.media_type
    try:
        yield context
    except BaseException:
        provider._discard_automatic(batch)
        raise
    if provider.has_automatic_actions(batch):
        context.after_response = partial(provider.release_automatic, batch)


def _request_error(error: OpenAPIRequestError) -> OpenAPIResponse:
    """Convert neutral request failures to DSP's schema-validated error response."""
    protocol_error = _schema_error(error.operation.operation_id, error.detail, error.status)
    return _protocol_error(protocol_error, error.request)


def _protocol_error(error: DspProtocolError, _request: OpenAPIRequest) -> OpenAPIResponse:
    """Convert a DSP protocol exception to the neutral response contract; a ``429`` carries ``Retry-After``."""
    retry_after = error.retry_after if isinstance(error, _RetryAfter) else _RETRY_AFTER_SECONDS
    headers = {"Retry-After": str(retry_after)} if error.status_code == 429 else {}
    return OpenAPIResponse(
        error.status_code, _complete_error_document(error), media_type="application/json", headers=headers
    )


def _adapt_protocol_error(provider: DspProvider, error: Exception, request: OpenAPIRequest) -> OpenAPIResponse:
    """Narrow the generic exception hook to DSP protocol exceptions.

    A party that expired while its message waited is answered as the gate
    answers an expired party: with the authenticator's challenge to the
    request's authorization.
    """
    if not isinstance(error, DspProtocolError):
        raise TypeError("DSP exception adapter received a non-DSP exception")
    authenticator = provider.authenticator
    if isinstance(error, _AuthorizationExpired) and authenticator is not None:
        authorization = request.header("authorization")
        kind: ProcessKind = "negotiation" if error.kind == "negotiation" else "transfer"
        refusal, www_authenticate = _challenge(authenticator, () if authorization is None else (authorization,), kind)
        return OpenAPIResponse(
            refusal.status_code,
            refusal.as_document(),
            media_type="application/json",
            headers={"WWW-Authenticate": www_authenticate},
        )
    return _protocol_error(error, request)


_MISSING = object()
_FIELD_VALUE = re.compile(r"[\x20-\x7e]+")
"""A non-empty printable-ASCII header field value."""


@dataclass(frozen=True, slots=True)
class _Party:
    """The values the gate validated, used for the rest of the request.

    ``process`` holds the stored ``providerPid`` and ``consumerPid`` of the
    process the request addresses, once the gate has resolved it as the
    party's own; it is ``None`` on the creation paths. ``batches`` collects the
    request's automatic-callback holders, whose admissions the gate gives
    back if the response never releases them.
    """

    party: str
    expires_at: datetime | None
    process: tuple[str, str] | None = None
    batches: list[_AutomaticBatch] = field(default_factory=list)


_CONSUMER: ContextVar[_Party | None] = ContextVar("httk_serve_dsp_consumer", default=None)
"""Party authenticated by the gate for the request being served."""


_PARTY_MAX_LENGTH = 4096
"""Most characters of the party identifier an authenticator may return.

The bound is fixed, independent of the ``identifier_length`` limit on
consumer-chosen identifiers: the party is server-side state, and a deployment
that tightens message identifiers must not break its own authenticated parties.
"""

_PARTY_LOG_LENGTH = 64
"""Most characters of a malformed party identifier that are logged."""


def _party(consumer: object) -> _Party:
    """Snapshot an authenticated party.

    :param consumer: What the authenticator returned for an accepted authorization.
    :return: The validated party identifier and expiry.
    :raises RuntimeError: If the authenticator returned no valid party.
    """
    party = getattr(consumer, "party", None)
    expires_at = getattr(consumer, "expires_at", _MISSING)
    if not isinstance(party, str) or party == "":
        raise RuntimeError("the consumer authenticator returned a malformed party")
    if expires_at is not None and (not isinstance(expires_at, datetime) or expires_at.utcoffset() is None):
        raise RuntimeError("the consumer authenticator returned a malformed expiry")
    return _Party(party, expires_at)


def _challenge(
    authenticator: ConsumerAuthenticator, authorizations: tuple[str, ...], kind: ProcessKind
) -> tuple[DspProtocolError, str]:
    """Return the authenticator's challenge to ``authorizations``: the area's error and its ``WWW-Authenticate`` value.

    :param authenticator: The provider's consumer authenticator.
    :param authorizations: The request's ``Authorization`` field values.
    :param kind: Process area of the request.
    :return: The error, with empty process identifiers, and the challenge.
    :raises RuntimeError: If the authenticator returned a malformed challenge.
    """
    challenge = authenticator.challenge(authorizations)
    status_code = getattr(challenge, "status_code", None)
    www_authenticate = getattr(challenge, "www_authenticate", None)
    code = getattr(challenge, "code", None)
    reason = getattr(challenge, "reason", None)
    if (
        type(status_code) is not int
        or status_code not in (400, 401)
        or not isinstance(www_authenticate, str)
        or not _FIELD_VALUE.fullmatch(www_authenticate)
        or not isinstance(code, str)
        or not isinstance(reason, str)
        or not code
        or not reason
        or not is_json_encodable_text(code)
        or not is_json_encodable_text(reason)
    ):
        raise RuntimeError("the consumer authenticator returned a malformed challenge")
    return authentication_failed(kind, status_code=status_code, code=code, reason=reason), www_authenticate


class _ConsumerGate:
    """Authenticate negotiation and transfer requests before anything else reads them.

    For a catalogue-only provider, every route under the negotiation or
    transfer area answers the uniform not-found error. Otherwise the request
    must carry exactly one ``Authorization`` field line that the provider's
    authenticator accepts; if not, the authenticator's challenge answers
    (``401``, or ``400`` for a malformed request, with ``WWW-Authenticate``;
    RFC 6750) before anything about the addressed process is looked up. An
    authenticated party must address one of its own processes on every path
    other than the two exact creation paths; otherwise the uniform not-found
    error answers. Both answer before the method or body is examined further.
    Every response in these areas carries ``Cache-Control: no-store``.

    :param app: Downstream ASGI application.
    :param provider: Provider whose authenticator and processes are consulted.
    """

    def __init__(self, app: ASGIApp, provider: DspProvider) -> None:
        self.app = app
        self.provider = provider

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        kind, provider_pid, creation = classify_route(scope["path"], scope.get("root_path", ""))
        if kind == "catalog":
            await self.app(scope, receive, send)
            return

        async def send_no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [(name, value) for name, value in message.get("headers", []) if name != b"cache-control"]
                message = {**message, "headers": [*headers, (b"cache-control", b"no-store")]}
            await send(message)

        authenticator = self.provider.authenticator
        if authenticator is None:
            response = JSONResponse(process_not_found(kind).as_document(), status_code=404)
            await response(scope, receive, send_no_store)
            return
        authorizations = [
            value.decode("latin-1") for name, value in scope["headers"] if name.lower() == b"authorization"
        ]
        consumer = authenticator.authenticate(authorizations[0]) if len(authorizations) == 1 else None
        if consumer is None:
            error, www_authenticate = _challenge(authenticator, tuple(authorizations), kind)
            response = JSONResponse(
                error.as_document(), status_code=error.status_code, headers={"WWW-Authenticate": www_authenticate}
            )
            await response(scope, receive, send_no_store)
            return
        party = _party(consumer)
        if not is_visible_ascii_identifier(party.party, _PARTY_MAX_LENGTH):
            # An authenticator bug, not a client error: the party must be a bounded visible-ASCII identifier.
            _LOGGER.error(
                "the consumer authenticator returned a party that is not a bounded visible-ASCII identifier: %r",
                party.party[:_PARTY_LOG_LENGTH],
            )
            await _route_error(scope, 500, "internal-error", "internal error", {})(scope, receive, send_no_store)
            return
        if not creation:
            process = await self.provider._owned_pids(kind, provider_pid, party.party)
            if process is None:
                response = JSONResponse(process_not_found(kind).as_document(), status_code=404)
                await response(scope, receive, send_no_store)
                return
            party = _Party(party.party, party.expires_at, process)
        token = _CONSUMER.set(party)
        try:
            await self.app(scope, receive, send_no_store)
        finally:
            _CONSUMER.reset(token)
            # A response's post-send hook releases its callbacks inside the call above;
            # those of a response that failed or was never sent are given back here.
            for batch in party.batches:
                self.provider._discard_automatic(batch)


def _route_error(scope: Scope, status_code: int, code: str, reason: str, headers: Mapping[str, str]) -> Response:
    """Answer a request that reached no operation with the DSP error document of its route's area.

    Under the negotiation and transfer areas the document echoes no request
    value, a ``404`` is the uniform :func:`~httk.serve.dsp.errors.process_not_found`
    document, other documents carry only the stored identifiers of a process
    the gate resolved as the party's own (otherwise ``""``), a ``405`` on a
    creation path allows only ``POST``, and the response carries
    ``Cache-Control: no-store``; elsewhere it is a ``CatalogError``.
    """
    route = classify_route(scope["path"], scope.get("root_path", ""))
    if route.kind == "catalog":
        return JSONResponse(error_document("catalog", reason, code=code), status_code, headers=dict(headers))
    if status_code == 404:
        document = process_not_found(route.kind).as_document()
    else:
        document = process_error_document(route.kind, reason, code, *_own_process())
    if status_code == 405 and route.creation:
        # The router reports the methods of the provider-process route that shadows this path.
        headers = {**headers, "Allow": "POST"}
    return JSONResponse(document, status_code, headers={**headers, "Cache-Control": "no-store"})


async def _not_found(request: Request, _error: Exception) -> Response:
    """Answer an unrouted path."""
    return _route_error(request.scope, 404, "not-found", "not found", {})


async def _method_not_allowed(request: Request, error: Exception) -> Response:
    """Answer a routed path with a method it does not serve, keeping ``Allow`` in a stable order."""
    headers = dict(error.headers or {}) if isinstance(error, HTTPException) else {}
    if "Allow" in headers:
        # The router joins a set of methods, whose order varies between processes.
        headers["Allow"] = ", ".join(sorted(method.strip() for method in headers["Allow"].split(",")))
    return _route_error(request.scope, 405, "method-not-allowed", "method not allowed", headers)


async def _internal_error(request: Request, _error: Exception) -> Response:
    """Answer an unexpected failure, wherever in the application it arose, without revealing its detail.

    Starlette re-raises the exception after this response, so the server logs it.
    """
    return _route_error(request.scope, 500, "internal-error", "internal error", {})


def _guard_rejection(scope: Scope, status: int) -> Response:
    """Answer a malformed path (``404``) or query (``400``) with the DSP error document of its area.

    The shared guard runs outside ``_Endpoints`` and ``_ConsumerGate``, so
    mounted endpoints and protocol areas answer alike.
    """
    if status == 400:
        return _route_error(scope, 400, "invalid-request", "invalid request", {})
    path, root_path = scope.get("path"), scope.get("root_path", "")
    if not isinstance(path, str) or not isinstance(root_path, str):
        scope = {**scope, "path": "", "root_path": ""}
    return _route_error(scope, 404, "not-found", "not found", {})


def _boundary_rejection(path: str, status: int, reason: str) -> Response:
    """Answer a request the request boundary refuses with the DSP error document of its area.

    A ``400`` or ``413`` carries the code ``invalid-message``, as the adapter's
    own body errors do, and a ``404`` the code ``not-found``; ``path`` is
    route-relative and selects the area only.
    """
    code = "not-found" if status == 404 else "invalid-message"
    return _route_error({"path": path, "root_path": ""}, status, code, reason, {})


def _endpoint_segment(key: object) -> str:
    """Validate one ``endpoints`` key as a single route-relative path segment."""
    if (
        not isinstance(key, str)
        or key in {"", ".", "..", ".well-known", DSP_VERSION}
        or "/" in key
        or _has_control_character(key)
        or not is_json_encodable_text(key)
    ):
        raise ValueError(
            "endpoints keys must be single path segments other than '.well-known' and the DSP version, "
            "without '/' or control characters"
        )
    return key


class _Endpoints:
    """Serve additional applications at exact single-segment paths below the DSP root.

    A request whose route-relative path is exactly ``/<key>`` goes to the
    application of that key; every other request, including ``/<key>/`` and
    any longer path, continues to DSP handling.

    :param app: Downstream DSP application.
    :param endpoints: Route-relative paths mapped to the applications served there.
    """

    def __init__(self, app: ASGIApp, endpoints: Mapping[str, ServeApp]) -> None:
        self.app = app
        self.endpoints = dict(endpoints)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = route_path(scope["path"], scope.get("root_path", ""))
            if path.startswith("/"):
                endpoint = self.endpoints.get(path[1:])
                if endpoint is not None:
                    await endpoint(scope, receive, send)
                    return
        await self.app(scope, receive, send)


def create_dsp_app(
    provider: DspProvider,
    *,
    debug: bool = False,
    endpoints: Mapping[str, ServeApp] | None = None,
) -> ServeApp:
    """Create a mountable serving application for one DSP provider.

    Routes, methods, body schemas, status codes, and media types are loaded from
    the packaged OpenAPI 3.1 contract. Request and response validation resolves
    only the packaged offline schema registry. Version discovery and the
    catalogue need no authorization. Catalogue requests are answered page by
    page as :meth:`~httk.serve.dsp.provider.DspProvider.catalogue` describes,
    taking the page reference from the ``page`` and ``snapshot`` query
    parameters; a malformed, out-of-range or stale reference answers the DSP
    ``404`` error document.

    For a catalogue-only provider (no authenticator), every negotiation and
    transfer path answers the DSP ``404`` error document without any lookup.
    Otherwise negotiation and transfer requests are authenticated first, by the
    provider's authenticator from the request's single ``Authorization`` field
    line, and bound to that party's processes and agreements. A request that
    authenticates no party (missing, duplicated, unrecognised, malformed or
    expired authorization) gets the authenticator's RFC 6750 answer: ``401``,
    or ``400`` for a malformed request, with a ``WWW-Authenticate`` challenge
    and a DSP error document that depends only on the authorization and the
    route. For an authenticated party, a process or agreement of another party
    and an unknown one receive the same ``404`` document (DSP: "If the client
    is not authorized, the Consumer or Provider MUST return an HTTP 404 (Not
    Found) response"). The authorization, and for a path addressing a provider
    process also that process's ownership, are checked before the method or
    body is examined. The ``agreementId`` of a transfer request is resolved for
    the party after the body passes schema validation, which depends only on
    the body, and before any other check. Every negotiation and transfer
    response carries ``Cache-Control: no-store``. A malformed answer from the
    authenticator is an internal error, including a party identifier that is
    not 1 to 4096 visible ASCII characters, a fixed bound independent of the
    ``identifier_length`` limit, which is logged.

    No response carries a value taken from the request. Error reasons are fixed
    server text, and a negotiation or transfer error document carries in
    ``providerPid`` and ``consumerPid`` only the identifiers stored on the
    authenticated party's own process that the path addresses; otherwise both
    are ``""``. The single exception is protocol-required: a party's own
    ``consumerPid``, which it chose, appears in the documents of its own processes.

    The request body is bounded by the ``request_body_bytes`` and
    ``json_depth`` of :attr:`~httk.serve.dsp.provider.DspProvider.limits`: a
    larger body answers ``413`` and a deeper one ``400``. The size limit and a
    malformed ``Content-Length`` are answered by the adapter's request boundary
    (see :func:`~httk.serve.http.openapi.create_openapi_app`) on any DSP path,
    after authentication and the ownership check, and before the method or
    body is examined; the ``endpoints`` applications are served ahead of it. A request that the
    provider's process or pending-callback limits refuse answers ``429`` with
    ``Retry-After: 30`` (see
    :meth:`~httk.serve.dsp.provider.DspProvider.request_negotiation`), and
    a consumer message still refused once it has waited for a provider
    callback of its process in flight answers ``429`` with ``Retry-After: 1``
    (see :class:`~httk.serve.dsp.provider.DspProvider`); the
    automatic callbacks of a response that fails or is never sent are not
    scheduled, and their admission is given back.

    Each startup of the application's lifespan first opens the provider's
    state handler, connecting a
    :class:`~httk.serve.dsp.multiprocess.MultiprocessMemoryStateHandler` to its
    :class:`~httk.serve.dsp.multiprocess.DspStateManager`. The startup fails,
    which stops a uvicorn server rather than respawning the worker, when the
    handler cannot open; when a provider with an authenticator keeps its state
    in a :class:`~httk.serve.dsp.state.SingleProcessMemoryStateHandler` while
    :data:`~httk.serve.dsp.multiprocess.DSP_STATE_MANAGER_VARIABLE` is set, so
    that the process is one worker among several; and, with a multiprocess
    handler, when a shared secret could not be read, or the authenticator
    reports :attr:`~httk.serve.http.AnonymousSessions.key_is_generated`. A
    provider with an authenticator then registers its worker, which fails
    when the handler, or its manager, holds the state of a provider with
    another ``service_id``. The shutdown of the provider's last running
    application closes the handler, unless the caller supplied it. The
    application's lifespan must therefore run: compose the application with
    :func:`~httk.serve.compose_asgi_apps`, since a Starlette ``Mount`` does
    not run the lifespan of what it mounts. These checks run only there.

    In provider mode, while the application runs, its lifespan runs
    :meth:`~httk.serve.dsp.provider.DspProvider.sweep_expired`, which terminates
    the open processes of parties whose authentication has expired, and takes
    over the automatic callbacks that lost providers sharing its state handler
    still owed. Shutdown stops the application's sweep and cancels the
    provider's pending automatic callbacks, including those started through
    another running application of the same provider. The provider counts its
    running applications, and those that began stopping: the shutdown of the
    last of them, of two stopping at once the later to begin, first gives
    those callbacks up to the provider's ``shutdown_drain`` to be delivered,
    and leaves the ones it then cancels owed, like a manual operation still in
    flight, for a later sweep of a provider sharing the state handler; only then is the callback poster the provider
    built for itself, if any, closed and replaced with a fresh one, so a
    delivery in flight through another application keeps its poster. Two
    applications created for one provider run two sweeps, which is harmless.

    A request that reaches no operation answers with the ``application/json``
    DSP error document of its path's area: an unrouted path, including any
    trailing-slash variant of a route (no redirects), with ``404``; a method
    the route does not serve with ``405`` and a sorted ``Allow`` (``POST`` on
    the two creation paths); and an unexpected failure anywhere in the
    application, including the authentication gate, with a ``500`` that
    reveals no detail, unless ``debug`` is set. The exception is then re-raised
    to the server, which logs it. Under the negotiation and transfer areas
    these are the uniform not-found document and documents whose process
    identifiers are empty, except that a ``405`` for a process the party owns
    carries that process's stored identifiers, with ``Cache-Control:
    no-store``. A decoded path
    containing a C0 control character or DEL answers the ``404`` before
    routing, authentication or ``endpoints``.

    Each ``endpoints`` entry serves its application at exactly the path
    ``/<key>`` below the DSP root, ahead of authentication and DSP routing; any
    other path, such as ``/<key>/``, is DSP's. The anonymous-session protocol of
    :mod:`httk.serve.http.sessions` places its token endpoint at
    ``POST <DSP root>/session``, so a provider authenticating with
    :class:`~httk.serve.http.AnonymousSessions` serves it with
    ``endpoints={"session": create_anonymous_session_app(sessions)}``.

    :param provider: In-memory provider whose business operations are exposed.
    :param debug: Whether Starlette debug responses replace the JSON ``500`` for unexpected failures.
    :param endpoints: Applications to serve at single route-relative path
        segments below the DSP root, keyed by segment.
    :return: Mountable serving application with the provider on ``app.state``.
    :raises TypeError: If ``provider`` is not a :class:`DspProvider`, or
        ``endpoints`` is not a mapping of serving applications.
    :raises ValueError: If an ``endpoints`` key is not a single path segment,
        is ``.well-known`` or the DSP version, or contains a control character.
    :raises RuntimeError: If the packaged contract uses an unsupported construct.
    """
    if not isinstance(provider, DspProvider):
        raise TypeError("provider must be a DspProvider")
    if endpoints is None:
        endpoints = {}
    if not isinstance(endpoints, Mapping):
        raise TypeError("endpoints must be a mapping of path segments to serving applications")
    served: dict[str, ServeApp] = {}
    for key, endpoint in endpoints.items():
        segment = _endpoint_segment(key)
        if not isinstance(endpoint, Starlette):
            raise TypeError("endpoints values must be serving applications")
        served[segment] = endpoint

    @asynccontextmanager
    async def lifespan(_app: ServeApp):
        provider._application_started()
        sweep: asyncio.Task[None] | None = None
        started = False
        try:
            await provider._open_state()
            if provider.authenticator is not None:
                sweep = asyncio.create_task(provider.sweep_expired())
            started = True
            yield
        finally:
            last = provider._application_stopping()
            try:
                if sweep is not None:
                    sweep.cancel()
                    with suppress(asyncio.CancelledError):
                        await sweep
                if sweep is not None and last:
                    await provider._shut_down()
                elif started or last:  # a failed start leaves a running application's callbacks alone
                    await provider.cancel_automatic()
            finally:
                try:
                    provider._application_stopped()
                finally:
                    # Decided only now: an application may have started while this one stopped.
                    if provider._running_applications == 0 and provider._owns_state:
                        await provider._state.close()

    contract = dsp_contract()
    operations = {
        **_OPERATIONS,
        "catalog_request": operation(
            MethodType(_catalog_request, provider), aliases={"body": "request"}, extras=("representation",)
        ),
    }
    exception_handlers: Mapping[type[Exception], Callable[[Exception, OpenAPIRequest], OpenAPIResponse]] = {
        DspProtocolError: partial(_adapt_protocol_error, provider)
    }
    limits: HttpLimits = {
        "request_body_bytes": provider.limits["request_body_bytes"],
        "json_depth": provider.limits["json_depth"],
    }
    app = create_openapi_app(
        contract,
        operations,
        implementation=provider,
        request_error_handler=_request_error,
        exception_handlers=exception_handlers,
        request_scope=partial(_scope, provider),
        scope_names=("_automatic_batch", "representation", "consumer", "consumer_expires_at"),
        lifespan=lifespan,
        debug=debug,
        path_converters={"id": "path"},
        limits=limits,
        boundary_error_response=_boundary_rejection,
    )
    app.router.redirect_slashes = False
    app.add_exception_handler(404, _not_found)
    app.add_exception_handler(405, _method_not_allowed)
    app.add_exception_handler(Exception, _internal_error)
    app.add_middleware(_ConsumerGate, provider=provider)
    if served:
        app.add_middleware(_Endpoints, endpoints=served)
    app.add_middleware(_RejectControlCharacters, respond=_guard_rejection)
    app.state.dsp_provider = provider
    return app


__all__ = ["DCAT_MEDIA_TYPE", "DCAT_PROFILE", "create_dsp_app"]
