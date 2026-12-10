"""Format exceptions as OPTIMADE JSON:API error responses."""

import logging
from typing import Any

from ..model.config import OptimadeConfig
from ..model.errors import OptimadeError
from ..model.request import EndpointResponse, RawRequest, representation_below_base
from ..model.versions import optimade_default_version
from .meta import generate_meta

_LOGGER = logging.getLogger(__name__)


def format_optimade_error(
    ex: Exception,
    request: RawRequest,
    config: OptimadeConfig,
    version: str = optimade_default_version,
) -> EndpointResponse:
    """Format an exception as an OPTIMADE error response.

    An :class:`~httk.serve.optimade.model.errors.OptimadeError` supplies the
    status, title, detail and optional ``source`` and ``meta`` members. Any
    other exception answers ``500`` with the fixed detail
    ``"Internal server error."`` and is logged server-side with its traceback;
    its message never reaches the response.

    :param ex: Exception raised while handling the request.
    :param request: Raw request used to construct response metadata.
    :param config: Service metadata configuration.
    :param version: API version to report in response metadata.
    :return: JSON:API error response.
    """
    error: dict[str, Any]
    if isinstance(ex, OptimadeError):
        response_code = ex.response_code
        title = ex.response_msg
        error = {"status": response_code, "title": title, "detail": ex.content}
        if ex.source is not None:
            error["source"] = dict(ex.source)
        if ex.meta is not None:
            error["meta"] = dict(ex.meta)
    else:
        response_code = 500
        title = "Internal Server Error"
        error = {"status": response_code, "title": title, "detail": "Internal server error."}
        _LOGGER.exception("unhandled exception while answering an OPTIMADE request", exc_info=ex)

    response = {
        "errors": [error],
        "meta": generate_meta(
            representation=representation_below_base(request.representation),
            api_version=version,
            config=config,
            data_returned=None,
            more_data_available=False,
        ),
    }

    return EndpointResponse(
        json_response=response,
        content_type='application/vnd.api+json',
        response_code=response_code,
        response_msg=title,
        encoding='utf-8',
    )
