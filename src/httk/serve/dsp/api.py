"""Adapt the bundled DSP OpenAPI contract through the public OpenAPI adapter."""

import re
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from httk.serve.http import ServeApp
from httk.serve.http.identifiers import is_json_encodable_text
from httk.serve.http.openapi import (
    OpenAPIRequest,
    OpenAPIRequestError,
    OpenAPIResponse,
    OperationBinding,
    OperationContext,
    create_openapi_app,
    operation,
)

from .catalogue import DCAT_MEDIA_TYPE, DCAT_PROFILE
from .config import DSP_VERSION
from .errors import authentication_failed, classify_route, process_not_found, route_path
from .models import DspProtocolError, ErrorKind
from .provider import DspProvider
from .validation import dsp_contract

_PROCESS = ("consumer",)
_CREATION = ("_automatic_batch", "consumer", "consumer_expires_at")

_OPERATIONS: Mapping[str, OperationBinding] = {
    "version_discovery": operation(DspProvider.version_document),
    "catalog_request": operation(DspProvider.catalogue, aliases={"body": "request"}, extras=("representation",)),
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


def _schema_error(operation_id: str, detail: str, path: Mapping[str, str], body: object) -> DspProtocolError:
    """Convert adapter validation errors into official protocol error objects."""
    mapping = body if isinstance(body, Mapping) else {}
    provider_pid = path.get("providerPid") or mapping.get("providerPid")
    consumer_pid = mapping.get("consumerPid")
    return DspProtocolError(
        _error_kind(operation_id),
        400,
        detail,
        code="invalid-message",
        provider_pid=provider_pid if isinstance(provider_pid, str) else None,
        consumer_pid=consumer_pid if isinstance(consumer_pid, str) else None,
    )


def _complete_error_document(error: DspProtocolError, path: Mapping[str, str], body: object) -> dict[str, Any]:
    """Fill mandatory process correlation fields when malformed input omitted them."""
    document = error.as_document()
    if error.kind in {"negotiation", "transfer"}:
        mapping = body if isinstance(body, Mapping) else {}
        document.setdefault("providerPid", path.get("providerPid") or mapping.get("providerPid") or "")
        document.setdefault("consumerPid", mapping.get("consumerPid") or "")
        for field_name in ("providerPid", "consumerPid"):
            value = document[field_name]
            if not isinstance(value, str) or any(0xD800 <= ord(character) <= 0xDFFF for character in value):
                document[field_name] = ""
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
            raise process_not_found(kind, request.path_params.get("providerPid", ""))
        extras["consumer"] = consumer.party
        extras["consumer_expires_at"] = consumer.expires_at
    batch = provider.automatic_batch()
    extras["_automatic_batch"] = batch
    context = OperationContext(extras=extras)
    if request.operation.operation_id == "catalog_request":
        representation = provider.select_catalogue_representation(request.header("accept"))
        context.extras["representation"] = representation
        context.media_type = representation.media_type
        context.headers = dict(representation.headers)
    yield context
    if provider.has_automatic_actions(batch):
        context.after_response = partial(provider.release_automatic, batch)


def _request_error(error: OpenAPIRequestError) -> OpenAPIResponse:
    """Convert neutral request failures to DSP's schema-validated error response."""
    protocol_error = _schema_error(
        error.operation.operation_id, error.detail, error.request.path_params, error.request.body
    )
    return _protocol_error(protocol_error, error.request)


def _protocol_error(error: DspProtocolError, request: OpenAPIRequest) -> OpenAPIResponse:
    """Convert a DSP protocol exception to the neutral response contract."""
    return OpenAPIResponse(
        error.status_code,
        _complete_error_document(error, request.path_params, request.body),
        media_type="application/json",
    )


def _adapt_protocol_error(error: Exception, request: OpenAPIRequest) -> OpenAPIResponse:
    """Narrow the generic exception hook to DSP protocol exceptions."""
    if not isinstance(error, DspProtocolError):
        raise TypeError("DSP exception adapter received a non-DSP exception")
    return _protocol_error(error, request)


_MISSING = object()
_FIELD_VALUE = re.compile(r"[\x20-\x7e]+")
"""A non-empty printable-ASCII header field value."""


@dataclass(frozen=True, slots=True)
class _Party:
    """The values the gate validated, used for the rest of the request."""

    party: str
    expires_at: datetime | None


_CONSUMER: ContextVar[_Party | None] = ContextVar("httk_serve_dsp_consumer", default=None)
"""Party authenticated by the gate for the request being served."""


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
            response = JSONResponse(process_not_found(kind, provider_pid).as_document(), status_code=404)
            await response(scope, receive, send_no_store)
            return
        authorizations = [
            value.decode("latin-1") for name, value in scope["headers"] if name.lower() == b"authorization"
        ]
        consumer = authenticator.authenticate(authorizations[0]) if len(authorizations) == 1 else None
        if consumer is None:
            challenge = authenticator.challenge(tuple(authorizations))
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
            error = authentication_failed(kind, provider_pid, status_code=status_code, code=code, reason=reason)
            response = JSONResponse(
                error.as_document(), status_code=status_code, headers={"WWW-Authenticate": www_authenticate}
            )
            await response(scope, receive, send_no_store)
            return
        party = _party(consumer)
        if not creation and not await self.provider.owns(kind, provider_pid, party.party):
            response = JSONResponse(process_not_found(kind, provider_pid).as_document(), status_code=404)
            await response(scope, receive, send_no_store)
            return
        token = _CONSUMER.set(party)
        try:
            await self.app(scope, receive, send_no_store)
        finally:
            _CONSUMER.reset(token)


def _endpoint_segment(key: object) -> str:
    """Validate one ``endpoints`` key as a single route-relative path segment."""
    if (
        not isinstance(key, str)
        or key in {"", ".", "..", ".well-known", DSP_VERSION}
        or "/" in key
        or any(ord(character) < 0x20 or ord(character) == 0x7F for character in key)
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
    catalogue need no authorization.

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
    authenticator is an internal error.

    Each ``endpoints`` entry serves its application at exactly the path
    ``/<key>`` below the DSP root, ahead of authentication and DSP routing; any
    other path, such as ``/<key>/``, is DSP's. The anonymous-session protocol of
    :mod:`httk.serve.http.sessions` places its token endpoint at
    ``POST <DSP root>/session``, so a provider authenticating with
    :class:`~httk.serve.http.AnonymousSessions` serves it with
    ``endpoints={"session": create_anonymous_session_app(sessions)}``.

    :param provider: In-memory provider whose business operations are exposed.
    :param debug: Whether Starlette debug responses are enabled for unexpected failures.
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
        try:
            yield
        finally:
            await provider.cancel_automatic()

    contract = dsp_contract()
    exception_handlers: Mapping[type[Exception], Callable[[Exception, OpenAPIRequest], OpenAPIResponse]] = {
        DspProtocolError: _adapt_protocol_error
    }
    app = create_openapi_app(
        contract,
        _OPERATIONS,
        implementation=provider,
        request_error_handler=_request_error,
        exception_handlers=exception_handlers,
        request_scope=partial(_scope, provider),
        scope_names=("_automatic_batch", "representation", "consumer", "consumer_expires_at"),
        lifespan=lifespan,
        debug=debug,
        path_converters={"id": "path"},
    )
    app.add_middleware(_ConsumerGate, provider=provider)
    if served:
        app.add_middleware(_Endpoints, endpoints=served)
    app.state.dsp_provider = provider
    return app


__all__ = ["DCAT_MEDIA_TYPE", "DCAT_PROFILE", "create_dsp_app"]
