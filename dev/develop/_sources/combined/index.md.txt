# Combined server

`httk serve STORE` serves one *httk-store* file as a website plus its OPTIMADE
API, and optionally the stored files themselves, from a single process:

| Path | Content |
| --- | --- |
| `/` | the web site (default: a browser for the store) |
| `/optimade/` | the OPTIMADE API (`/optimade` redirects) |
| `/data/...` | bytes of registered stored files, only with `--data-path` or a served workspace |

```bash
httk serve STORE --check --data-path /path/to/workspaces
httk serve STORE --data-path /path/to/workspaces --port 8080
```

`STORE` is an SQLite or DuckDB store, e.g. written by `httk collect --into`.
Other options:

| Option | Meaning |
| --- | --- |
| `--data-path PATH` or `NAME=PATH` | Filesystem location of the stored files, served at `/data/`; see below. `NAME=PATH` is repeatable. Exclusive with `--data-url`. |
| `--data-url URL` | External file server that replaces the leading `data` of stored file URLs (absolute http(s) URL, or a root-relative `/...` path); no `/data/` route. |
| `-w WORKSPACE` | The workspace (registered name or directory) whose files to serve and in which `--run` selects jobs; default: the workspace the working directory is in, or, with `--run`, an existing default workspace. Needs *httk-workflow*. See below. |
| `--run SELECTOR` | Print the page of the stored run of each job the selector names (job tag, key or UUID); repeatable. See below. |
| `--public-url URL` | Public URL of the whole server; default derives from each request. |
| `--allowed-host HOST[:PORT]` | Without `--public-url`, a host the `Host` header may name; repeatable. As for {doc}`../optimade/deployment`. |
| `--site DIR` | Serve your own site at `/` instead of the default one. |
| `--optimade-config TOML`, `--record-class MODULE:CLASS` | As for {doc}`../optimade/deployment`. |
| `--host`, `--port`, `--uds`, `--root-path`, `--workers N`, `--no-access-log` | As for `httk serve STORE --no-site`. |

`--check` opens the store and requests the OPTIMADE endpoints and site pages
in-process without serving. With `--no-site` the same command serves only the
OPTIMADE API ({doc}`../optimade/deployment`), and `--site DIR` without a
`STORE` serves only a site ({doc}`../web/index`).

From Python:

```python
from httk.serve.combined import create_combined_app

app = create_combined_app(store, data_path="/path/to/workspaces")  # an ASGI application
```

It takes the same choices as keyword arguments (`site`, `data_path`,
`data_url`, `public_base_url`, `root_path`), and the allowed hosts as
`OptimadeConfig(allowed_hosts=...)` in `config`; the caller keeps ownership of
`store`.

## Serving files

Stored file URLs look like `data/<workspace name>/<path>`. `--data-path` names
where the files are on disk, and the server sends the bytes itself at `/data/...`.
Either one `PATH` holding each workspace at `PATH/<workspace name>`:

```bash
httk serve STORE --data-path /srv/workspaces
```

or one or more `NAME=PATH` entries, giving workspace `NAME`'s files at `PATH`
(no symlinks needed, so the old `ln -s` recipe is unnecessary):

```bash
httk serve STORE --data-path diamond=/work/diamond --data-path ice=/work/ice
```

In Python, `data_path` is a path or a `{name: path}` mapping.

Only files registered in the store are served (exact stored-URL match); the
final path component may not be a symlink and the on-disk size must match the
registered size. Files download as attachments. Served `files.url` values are
absolute: `<request origin>[<root path>]/data/<name>/<path>`, or
`<public base URL>/data/<name>/<path>`.

To use an external file server instead, give `--data-url URL` (or `data_url=`):
it replaces the leading `data` of stored URLs, and the remainder is
percent-encoded.

## Serving a workspace's results

Run from inside a workspace, with `-w WORKSPACE`, or with `--run` (which
otherwise uses the existing default workspace), `httk serve` also serves that
workspace's files, job inputs and postprocess outputs, without `--data-path`,
and `--run` prints where to start browsing:

```bash
httk collect --postprocess report --into results.sqlite --id-base mydb
httk serve results.sqlite --run silicon
```

```text
Files: workspace default (/home/me/project/workspace)
Run silicon--0c4f…: http://127.0.0.1:8080/entry?type=_httk_runs&id=mydb-1-1
```

The files are served as `--data-path NAME=ROOT` would serve them, NAME being
the workspace's name in the stored URLs, and only when the store holds a file
under `data/NAME/` and, if it holds runs, a run of this very workspace.
Otherwise a warning says why the files are not served: no stored files of the
workspace (a store built elsewhere, or a workspace renamed since collecting),
or a store collected from another workspace of the same name. An explicit
`--data-path` or `--data-url` always wins. A workspace around the working
directory that cannot be read is ignored with a warning; named with `-w`, it
is an error.

`--run` takes the job selectors of the `httk job` commands; without `-w`, it
resolves them in the workspace the working directory is in, else in an
existing default workspace. A job that is unknown, ambiguous, or has no run in
the store is an error before serving; collect it first with `httk collect
--into STORE`. With `--site DIR` or `--no-site` the printed URL is the run's
OPTIMADE entry. With `--check` it is under `--public-url`, else under
`--root-path`, else relative to the server root.

## Default site

- **Home**: the entry types served, with counts and the kinds of result records.
- **Browse**: pick a type or kind, build conditions from the queryable
  properties only, or type a raw OPTIMADE filter; results link to entries.
- **Entry**: record values with units, file downloads, structures, and run
  provenance: inputs and outputs, produced by / used by, followed by, and
  alternatives with their staged input files.

`--site DIR` replaces it with your own site (at least an index page). The
default site's source is in the package, under `httk/serve/combined/site/`;
copy it as a starting point. Its pages use the built-in widgets
{doc}`../web/widgets` describes (`optimade_catalog`, `optimade_browser`,
`optimade_entry`).

## Security

There is no authentication: anyone who can reach the server can read the store
through OPTIMADE. Without `--public-url`, the OPTIMADE API answers only requests
whose `Host` header names an allowed host (`--allowed-host`; by default the
loopback names and the address the connection arrived on), because its links
are built from that header. Its error responses never repeat request text
except as described in {doc}`../optimade/how_it_works`. Only registered files are downloadable. A custom multi-worker
site using `httk.serve.table` needs `HTTK_SERVE_WEB_TABLE_TOKEN_SECRET` set,
so all workers share the cursor token secret.
