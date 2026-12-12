# Untrusted requests: limits and no echo

The applications built by `create_openapi_app`, `json_get_app`,
`jsonld_get_app`, `create_file_map_app` and `compose_asgi_apps` treat every
request as untrusted. They bound what a client can make them buffer or walk,
and they never send any part of a request back.

## Limits

`create_openapi_app` takes one optional `limits=` mapping, an `HttpLimits`.
Every key is optional; omitted keys keep their defaults, which are generous
for legitimate traffic:

| Key | Default | Meaning |
|---|---|---|
| `request_body_bytes` | 16 MiB (16 777 216) | largest accepted request body; a larger one answers `413` |
| `json_depth` | 256 | deepest accepted nesting of JSON arrays and objects; a top-level object or array is depth 1 |

```python
from httk.serve.http.openapi import create_openapi_app

app = create_openapi_app(
    contract,
    operations,
    request_error_handler=handle_request_error,
    limits={"request_body_bytes": 1024 * 1024, "json_depth": 64},
)
```

`resolve_limits(limits, defaults)` merges a partial mapping onto its defaults
(`DEFAULT_HTTP_LIMITS` here) and returns a read-only mapping. An unknown key
or a non-positive value is a `ValueError`; a value that is not an `int`,
including `True` and `False`, is a `TypeError`. It is generic over the key set,
so a protocol package can define a larger structure whose defaults include
these keys and resolve it the same way.

### The request boundary

Every application `create_openapi_app` builds is wrapped in a
`RequestBoundary` (from `httk.serve.http`) with its `request_body_bytes`
limit. It bounds every request before the adapter routes it, whether or not
its operation reads a body, and an unrouted path too; middleware a caller adds
to the application afterwards runs before it:

- a decoded `path` or `root_path` holding a C0 control character or DEL
  answers `404`;
- a `Content-Length` must be one field of decimal digits only (`400`
  otherwise) and within `request_body_bytes` (`413` otherwise), checked before
  anything is read;
- the body is counted chunk by chunk as the application reads it, so a chunked
  body is bounded too: once it exceeds the limit, the application's next read
  fails, whatever it sends from then on is dropped, and the boundary answers
  `413` itself, unless a response had already started;
- once the client has disconnected before the response is complete, nothing
  more is sent, and what the application raises is logged at `DEBUG` only.

These answers lie outside the OpenAPI contract: they may come on any
operation, including one that declares neither `400` nor `413`, and they are
never checked against it. They are fixed plain text, or the application's own
format through `boundary_error_response=`, which a protocol with its own error
documents should pass. It is called with the request path relative to the
application's mount point (to choose the format only, never to be sent), the
status and a fixed reason (`BODY_TOO_LARGE`, `BODY_LENGTH_INVALID` or
`"not found"`):

```python
from starlette.responses import JSONResponse


def boundary_error(_path: str, status: int, reason: str) -> JSONResponse:
    return JSONResponse({"detail": reason}, status_code=status)


app = create_openapi_app(
    contract,
    operations,
    request_error_handler=handle_request_error,
    boundary_error_response=boundary_error,
)
```

Any other ASGI application can install it too:
`app.add_middleware(RequestBoundary, request_body_bytes=..., error_response=...)`.

### Reading the body

The adapter reads a request body only for an operation that declares one, and
applies the same checks itself: a `Content-Length` must be decimal digits only
(`400` otherwise) and within `request_body_bytes` (`413` otherwise) before
anything is read, and the body is then counted chunk by chunk. Behind the
boundary, which answers first, these reach the `request_error_handler` only if
the boundary is removed; a client that disconnects mid-body gets a `400` there. A body
whose length differs from its declared `Content-Length`, shorter or longer,
is a `400`. The request must carry exactly one `Content-Type` field naming
`application/json` (header names are matched case-insensitively); a missing,
different or repeated field is a `400`. The body
must be strict UTF-8 JSON: no `NaN` or `Infinity` literals, no number that
overflows to infinity (such as `1e400`), no lone surrogate in any string or
object key, and no nesting deeper than `json_depth`, which also covers
documents too deep for Python's parser. Each failure reaches the
`request_error_handler` as an `OpenAPIRequestError` whose `status` is `413`
for an oversized body and `400` otherwise; the handler should answer with that
status, and the contract should declare it.

The checks after parsing cost a fraction of the parse itself: the nesting
walk runs once per array or object, and the surrogate check runs only when
the text holds a `\uD800`-`\uDFFF` escape, since strict UTF-8 decoding
already rejects encoded surrogates. Measured on one CPU core with Python
3.12, the slowest documents found take about 0.4 s per MiB to parse and check
(16 MiB arrays of 250-deep nested arrays, about 6.5 s, of which 3.5 s is
`json.loads`); arrays of empty objects or of numbers take 0.05 to 0.1 s per
MiB and string-heavy documents less. The default limit is generous for
legitimate traffic, not cheap for hostile traffic: a protocol package should
set `request_body_bytes` to what its messages actually need.

## No echo

No response contains a value taken from the request (path, query, headers or
body), not even escaped. A crafted link must not make the server's response
carry text an attacker chose, which a reader would attribute to the server's
operator.

This is the default across *httk-serve*. A few echoes are kept on purpose,
because a protocol or a useful feature needs them. Each one was audited and is
framed so that no reasonable reader takes it for a statement by the operator:

- The OPTIMADE unversioned redirect keeps the request's query and redirects
  only paths that name a served endpoint, so other paths answer `404`
  instead of reappearing in `Location`; and
  `meta.query.representation` repeats the request, as the OPTIMADE
  specification requires.
- An OPTIMADE filter syntax error carries an excerpt of at most 40 characters
  of the filter, under a fixed title saying that it is the filter the request
  supplied.
- A property name the service does not serve is quoted in a sentence that
  says the request named it, after a grammar check that admits only property
  identifiers.

The [OPTIMADE error responses](../optimade/how_it_works.md) and the
[web site application](../web/untrusted_input.md) describe their own rules.

- The `detail` of every adapter-generated `OpenAPIRequestError` is fixed
  server text. It may name a parameter as the contract declares it, but never
  a value; such a parameter name comes from the operator's contract, not from
  the request. A JSON Schema mismatch is described only by the class of the failed
  keyword ("a required member is missing", "a member has the wrong type",
  "the document contains an unexpected member", "a member has an unsupported
  value", "a member has an invalid format", "a member is out of range", or
  "the request document does not match the contract"); the instance, its
  location and property names are never used. A `request_error_handler` that
  places `detail` in its response therefore stays echo-free.
- The `404`, `405`, `406` and `500` answers the applications generate
  themselves are fixed plain text. Headers are server-built: `Allow`, `ETag`,
  `Link`, `Content-Type` and the operator's settings, never `Accept`.
- Trailing-slash redirects are disabled, because Starlette builds their
  `Location` from the request's `Host` header. A slash variant of a route is
  a `404`. The one redirect kept is `compose_asgi_apps`'s answer to a prefix
  mount path without its slash (an exact mount has none): `307` to that path with `/`, a relative target made
  of the deployment's `root_path` and the configured mount path only, without
  the request's query.
- A decoded path or `root_path` holding a C0 control character (U+0000 to
  U+001F) or DEL answers the plain `404` before routing, because Starlette's
  route patterns would otherwise admit a final newline. Under
  `compose_asgi_apps` the composing parent answers it, unless the path routes
  below the prefix mount of a child built by one of these constructors, which
  then answers in its own error style; no other child sees such a path.
- A raw query string that is not valid UTF-8 answers a fixed plain `400`
  under the same guard, because Starlette decodes it strictly and a server
  such as uvicorn's httptools parser passes such bytes through.
- Identifiers and URLs a protocol stores from a request are admitted with
  fixed-text checks, so a refusal never repeats them:
  `is_visible_ascii_identifier(value, max_length)` accepts only 1 to
  `max_length` visible ASCII characters (`0x21` to `0x7E`, no whitespace,
  control or non-ASCII characters), and `check_callback_url` admits a
  callback URL for [webhook delivery](webhooks.md#admitting-a-callback-url).
- `json_get_app` validates its header settings (`media_type`, `profile`,
  `cache_control`, `cors_allow_origin`) at construction: each must be a
  single-line value of visible ASCII, and `profile` an IRI without spaces,
  `<`, `>` or `"`.

## Debug mode

`debug=True` makes Starlette render its debug error page, which shows request
headers, bodies and frame locals. It is for local development only and must
never be enabled on a reachable deployment.
