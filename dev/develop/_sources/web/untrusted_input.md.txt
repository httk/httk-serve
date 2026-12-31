# Untrusted requests: no echo, limits and headers

A site application built by `create_asgi_app` or `serve` treats every request
as untrusted. It never sends text taken from the request back, unless a site
author deliberately prints request data in a template (see
[Request data in templates](#request-data-in-templates)). A crafted link must
not make the site's own page say something an attacker chose, such as "We have
moved our login portal to …", which a reader would attribute to the site's
operator. The rules follow the shared HTTP layer's
{doc}`../http/untrusted_input`.

## Error answers

- A missing route answers `404` with the site's own `404` content page when
  it has one (`content/404.md`, as the {doc}`../combined/index` default site
  ships), otherwise with the plain text `Not Found`. The page is rendered
  without any request data: `page.relurl`, `page.absurl` and
  `page.functionurl` name the `404` route, never the requested path. Only
  `page.relbaseurl` follows the depth of the requested path, so the page's
  relative links and styles resolve wherever it is served.
- Every other failure (a template, widget, front-matter or function error, or
  any unexpected exception) answers a fixed plain-text `500 Internal Server
  Error`. The full diagnostic, including source paths and snippets, goes only
  to the `httk.serve.web.runtime.asgi` logger. Run
  `httk serve --site DIR --check` to see the same diagnostics while writing a
  site.
- A request beyond a bound answers fixed text: `400 Bad Request` for a
  malformed body or a table widget query beyond the table bounds (too many
  keys, oversized keys or values, or a continuation token that would be too
  large), and `413 Content Too Large` for a body over the size limit. Neither
  says which bound was exceeded.
- `debug=True` instead re-raises failures to Starlette's debug page, which
  shows request data. It is for local development only.

## Routes

A decoded request path holding an empty segment (`//`), a `.` or `..` segment,
leading or trailing whitespace, a backslash, or a control character answers the
`404` above. The paths the site supports are unchanged: `/`, `/page`, `/page/`
(one trailing slash), and `/page.html` for a `page.md` source. No other suffix
is an alias (`/page.rst` does not serve `page.md`), a static file or a content
file named with its extension takes no trailing slash, and a source whose stem
holds dots, such as `release-2.1.md`, is served at `/release-2.1`. Trailing-slash
redirects are off and no other redirect is issued.

The route a page is rendered under, and so `page.relurl`, `page.absurl`,
`page.functionurl`, `page.relbaseurl`, the table widget's `data-route`,
`ProviderContext.route`, continuation tokens and default widget ids, is derived
from the matched source file relative to `content/`. It never carries other
request text. (On a case-insensitive file system a request may still choose the
letter case of an existing file name.)

## Limits

`create_asgi_app` and `serve` take an optional `limits=` mapping, an
`HttpLimits` resolved onto `DEFAULT_WEB_LIMITS`:

| Key | Default | Meaning |
|---|---|---|
| `request_body_bytes` | 1 000 000 | largest accepted page `POST` body; a larger one answers `413` |
| `json_depth` | 256 | deepest accepted nesting of a JSON page body; a deeper one answers `400` |

```python
from httk.serve.web import create_asgi_app

app = create_asgi_app("src", limits={"request_body_bytes": 256 * 1024})
```

Every page `POST` body, whatever its content type, is read through the shared
bounded reader: a `Content-Length` must be decimal digits only (`400`
otherwise) and within the limit (`413` otherwise) before anything is read, and
the body is counted chunk by chunk, so a chunked body is bounded too. A body
whose length differs from its declared `Content-Length` answers `400`. The body
is then parsed from those bytes by its exact media type (parameters such as
`charset` aside); a request with more than one `Content-Type` field answers
`400`:

- `application/x-www-form-urlencoded`: at most 1 000 fields, otherwise `400`.
- `application/json`: strict UTF-8 JSON within `json_depth`, without `NaN`,
  `Infinity`, overflowing numbers or lone surrogates (`400` otherwise); the
  scalar members of an object become `postvars`. A body that is not JSON at
  all gives empty `postvars`, as before.
- `multipart/form-data`: Starlette's `MultiPartParser` over the bounded bytes,
  with at most 1 000 fields and 100 files, otherwise `400`. A file field's
  `postvars` value is its file name; the content is discarded.

The table pagination endpoint accepts at most 64 000 bytes, or
`request_body_bytes` when that is smaller, parsed as strict JSON within
`json_depth` with no duplicate keys; any other or more than one `Content-Type`
answers `415`.

## Headers and caching

Every page and static file, and every fixed-text answer the site application
gives itself (`400`, `404`, `405`, `413` and `500`, including those under
`/_httk/serve/`), carries `X-Content-Type-Options: nosniff` and
`X-Frame-Options: SAMEORIGIN`. A request with a method other than `GET`, `HEAD`
or `POST` answers `405 Method Not Allowed` with `Allow: GET, HEAD, POST`. No
Content-Security-Policy is set by default. `headers=` adds or overrides these
headers; a `None` value removes a default:

```python
app = create_asgi_app(
    "src",
    headers={
        "Content-Security-Policy": "default-src 'self'",
        "X-Frame-Options": None,  # allow framing from any origin
    },
)
```

Static files are streamed from disk and honour byte-range requests. Four
kinds of answer do not carry these page headers. The shared request
guard in front of the application answers a fixed plain `404 Not Found` for a
path with a control character and a fixed plain `400 Bad Request` for a query
string that is not valid UTF-8 before the site application runs. The table
pagination endpoint answers JSON, and its fixed-text errors, with only
`Cache-Control: no-store` and `X-Content-Type-Options: nosniff`. A widget
asset carries `X-Content-Type-Options: nosniff` and a one-hour public
`Cache-Control`. Starlette answers a malformed `Range` header on a static file
with its own fixed plain `400` and an unsatisfiable one with `416`; neither
repeats request text.

A page additionally carries `Cache-Control: no-store` exactly when a shared
cache that keys on the URL could otherwise serve one visitor's page to another:

- it holds an expiring continuation token (a table widget with another page),
  or a widget's `WidgetRenderResult` set `no_store=True`; or
- it was built from request data the URL does not carry: the request is not a
  `GET` or `HEAD` (so it may carry a body and `postvars`), or the template or a
  site function read the request headers (`request.headers`, also reachable
  through a function's `global_data["request"]`).

A page that uses only the URL query (`query`) does not get it: the query is part
of the cache key. Static files keep their caching, the widget assets keep
`Cache-Control: public, max-age=3600`, and the table pagination endpoint always
answers `no-store`.

## Request data in templates

`query`, `postvars` and `request` (including `request.headers`) in a template
are request data. A template that prints them, for example
`{{ query.q }}`, makes the page repeat what a link or form sent, even though
Jinja escapes it. Print request data only where a reader sees it as their own
input, as a form field's value or after a fixed label:

```html
<label>Search <input name="q" value="{{ query.q }}"></label>
<p>Results for your search: <q>{{ query.q }}</q></p>
```

Never place request data in sentences that read as the site's own statements.
Use `|urlencode` when request data goes into a link.

## Site functions

A site function named in a `*-function` front-matter entry receives only the
parameters its spec declares (required, `?`optional, or `!`absent names), plus
`global_data`. A function whose `execute` accepts `**kwargs` receives every
request parameter, as before. An extra query parameter therefore never makes a
page fail.

## Publishing

`publish` copies static files under the same containment rule as serving: a
file whose resolved path leaves `static/`, such as a symbolic link to a file
elsewhere, is skipped, with a logged warning and an entry in the report's
`warnings`.
