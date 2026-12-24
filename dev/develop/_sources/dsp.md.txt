# DSP minimal and DCAT-AP minimal public catalogues

`httk.serve.dsp` implements a DSP 2025-1 minimal public-catalogue feature set.
Publications can be declared inline or stored under the non-OPTIMADE
`DspPublicationEntry` family. Negotiation and transfer state remains in
memory, while every catalogue request reads a fresh snapshot from the
caller-owned store. A provider is either catalogue-only or, given a consumer
authenticator, also negotiates and transfers on behalf of authenticated
parties; see [Provider modes and consumer identity](#provider-modes-and-consumer-identity).
Every request is untrusted input: see
[Untrusted input: limits, identifiers and no echo](#untrusted-input-limits-identifiers-and-no-echo).

Official DSP discovery uses:

```text
GET  /dsp/.well-known/dspace-version
POST /dsp/2025-1/catalog/request
```

`GET /dsp/2025-1/catalog` is intentionally not implemented: it is not a DSP
2025-1 endpoint. A caller that also publishes a JSON-LD representation can
mount the vocabulary-neutral `httk.serve.http.jsonld_get_app`; discovery
and protocol-specific validation belong to that caller.

## Store-native catalogue

```python
from httk.core import Dataset, DatasetDistribution
from httk.store import SqliteStore
from httk.serve.dsp import (
    DCAT_AP_3_0_1_PROFILE,
    DCAT_AP_MINIMAL_PROFILE,
    DspDatasetPublication,
    DspProvider,
    DspProviderConfig,
    DspPublicationEntry,
    DspPublicationRecord,
)
from httk.core import Service

publication = DspDatasetPublication(
    dataset=Dataset(
        id="https://provider.example/datasets/one",
        title="Dataset one",
        description="An example dataset.",
        publisher_id="https://provider.example/participants/provider",
        publisher_name="Provider",
        distributions=(
            DatasetDistribution(
                access_url="https://provider.example/files/dataset.csv",
                byte_size=123,
                sha256="…publisher-computed lowercase SHA-256…",
            ),
        ),
    ),
)
store = SqliteStore(
    entry_records={DspPublicationEntry: DspPublicationRecord},
)
store.save(DspPublicationRecord(dataset=publication))
store.save(DspPublicationRecord(service=Service(
    id="https://catalogue.example/services/dcat-ap",
    title="Public DCAT-AP catalogue",
    endpoint_url="https://catalogue.example/dcat-ap",
    conforms_to=(DCAT_AP_MINIMAL_PROFILE, DCAT_AP_3_0_1_PROFILE),
)))

config = DspProviderConfig(
    public_base_url="https://provider.example",
    dsp_mount="/dsp",
    service_id="https://provider.example/services/dsp",
    service_title="Public DSP service",
    participant_id="https://provider.example/participants/provider",
    catalog_id="https://provider.example/catalogues/main",
    catalog_title="Main catalogue",
    catalog_description="Published datasets.",
    dcat_ap_content_negotiation=True,
)
provider = DspProvider(config, store=store)
```

The store must declare `DspPublicationEntry` mapped solely to
`DspPublicationRecord`; neither application closes the store or database. Later
dataset or service envelope saves become visible without rebuilding the
provider. Duplicate dataset, offer, or distribution IDs and inconsistent
publishers are rejected when a snapshot is built. For fixed declarations, use
`DspProvider(config, publications=(DspPublicationRecord(dataset=publication),))`;
exactly one source is required.

## Provider modes and consumer identity

`DspProvider` runs in one of two modes, selected by its `authenticator`
argument:

- **Catalogue-only** (no authenticator). The application serves version
  discovery, catalogue requests and dataset requests. Every negotiation and
  transfer path answers the DSP `404` error document without any lookup, the
  access service conforms only to `config.dsp_profile` (it does not claim
  `DSP_2025_1_SPECIFICATION`, since negotiation and transfer are not served),
  the version entry carries no `auth` object, and the Python negotiation and
  transfer methods raise `RuntimeError`.
- **Provider** (authenticator given). Every negotiation, agreement and transfer
  is bound to the party the authenticator identifies from the request's
  `Authorization` header. The access service also claims
  `DSP_2025_1_SPECIFICATION`, and the version entry carries the
  authenticator's `auth` object.

An authenticator is any object with an `auth` mapping and `authenticate` and
`challenge` methods (the structural `ConsumerAuthenticator` protocol).
`httk.serve.http.AnonymousSessions` is one; see
[Anonymous sessions](http/sessions.md). Its protocol places the token endpoint
at `POST <DSP root>/session`, which `create_dsp_app` serves through its
`endpoints` argument:

```python
from httk.serve.dsp import DspProvider, MultiprocessMemoryStateHandler, create_dsp_app
from httk.serve.http import AnonymousSessions, create_anonymous_session_app

key = MultiprocessMemoryStateHandler.from_environment().shared_secret("anonymous-sessions")
sessions = AnonymousSessions(key=key)
provider = DspProvider(config, store=store, authenticator=sessions)
app = create_dsp_app(provider, endpoints={"session": create_anonymous_session_app(sessions)})
```

Each worker process of the server builds this application; see
[Deploying](#deploying) for the state handler, the session key and the
agreement store.

Each `endpoints` key is one route-relative path segment below the DSP root
(not `.well-known`, not the DSP version, without `/` or control characters),
and its application is served at exactly that path, ahead of authentication and
DSP routing. Any other path, including `session/`, stays DSP's.

In provider mode, the HTTP application authenticates every negotiation and
transfer request before anything about the addressed process is looked up:

- The request must carry exactly one `Authorization` field that the
  authenticator accepts. Otherwise it answers as the authenticator's
  `challenge` says: `401`, or `400` for a malformed request such as two
  `Authorization` fields, with an RFC 6750 `WWW-Authenticate` challenge. The
  answer depends only on the authorization and the route.
- An authenticated party that addresses a process it does not own gets the
  same `404` document as for an unknown process, before the method or body is
  examined. Only the two creation paths, `negotiations/request` and
  `transfers/request`, skip this check. A transfer request under another
  party's agreement also answers `404`, indistinguishable from an unknown
  agreement.
- Every DSP answer on a negotiation or transfer path, success or error,
  carries `Cache-Control: no-store`, including the internal error that answers
  a misbehaving authenticator (a malformed party or challenge), unless the
  application was created with `debug=True`. A party identifier that is not
  1 to `identifier_length` visible ASCII characters is such a malformed party:
  it answers the DSP `500` and is logged once at `ERROR`, truncated and quoted.

A request that reaches no operation also gets a DSP JSON error document of its
path's area: an unrouted path `404` (trailing-slash variants of routes are not
redirected), an unsupported method `405` with a sorted `Allow` header (`POST`
on the two creation paths), and an unexpected failure anywhere in the
application, the authentication included, a `500` with code `internal-error`
and no detail, unless the application was created with `debug=True`; the
exception is re-raised to the server, which logs it. Under the negotiation and
transfer areas these are the uniform not-found document or documents with an
empty `providerPid` and `consumerPid`, except that a `405` for a process the
party owns carries that process's stored identifiers, with `Cache-Control:
no-store`. A decoded path containing a C0 control
character or DEL answers the `404` before routing, authentication and the
`endpoints` applications, since Starlette's route patterns would otherwise
admit a final newline. A path with a newline before its end never reaches a
mounted DSP application; the composing parent answers its own `404`. The
composing parent also answers its other own, non-DSP responses outside the DSP
application: a bare mount root such as `/dsp` answers `307` with `Location:
/dsp/` (under the deployment's `root_path`; built from configuration only, never
from `Host`, and without the request's query), and paths that reach no mount
answer a plain-text `404`.

DSP 2025-1 requires `404` when "the client is not authorized". `httk.serve.dsp`
reads that as covering authorization, which processes an identified party may
reach, and answers authentication failures with RFC 6750 `401` and `400`
instead, so that a client can tell a missing or expired token from a foreign
process. The `401` and `400` bodies are still schema-valid DSP error documents
of the addressed area, with an empty `providerPid` and `consumerPid`, and the packaged OpenAPI
contract declares them on all twelve negotiation and transfer operations. The
Eclipse DSP TCK does not exercise this path.

An agreement's `assignee` is the authenticated party, and a negotiation or
transfer belongs to the party that created it; `NegotiationRecord.consumer`
and `TransferRecord.consumer` record it, together with the party's
authentication expiry. Transfer requests are idempotent per party: repeating
a request with the same party and `consumerPid` returns the original transfer,
a reuse with a different agreement, callback or format answers
`400 duplicate-process`, and other parties' `consumerPid` values are never
considered. The Python process methods take the party as `consumer=` (and
`consumer_expires_at=` on the two creation methods), so an application that
drives the provider directly binds processes the same way.

Provider transitions (agreement, finalization, transfer start) run
automatically after each accepted request while the public, mutable
`automatic_progression` attribute is true (the constructor default). Set it to
false to drive them through `send_agreement`, `finalize_negotiation`,
`start_transfer` and the other provider methods. `start_transfer` reads the
catalogue again: the agreement's dataset must still be served in the
transfer's format, and the start message carries the data address of the
distribution served at that moment; otherwise it raises `400
invalid-agreement` and sends nothing. When the offered dataset has
left the catalogue, `send_agreement` terminates the negotiation with code
`invalid-offer`, and agreement verification answers `invalid-agreement`; a
publication source without any dataset counts as having withdrawn them all.
Rejected state transitions raise `TransitionRejected` inside the state
repository and answer `400 invalid-transition` over HTTP.

The provider commits each of its callbacks (an offer, the agreement, the
finalization, a start, a suspension, a termination) only once the consumer
has acknowledged it, so a consumer that sends its next message right after
acknowledging (its verification after the `ContractAgreementMessage`, its
completion after the `TransferStartMessage`) may find the callback not yet
committed. Such a message waits, in the worker that received it, until the
callback is committed or has failed, trying its step again with pauses
growing from 10 ms to 200 ms, and is then answered as it would have been after
it. A failed callback usually leaves the process out of sync or terminated,
so the message is then an invalid transition, `400`; a consumer termination
is still accepted on an out-of-sync process, and one that finds the process
terminated once it has waited succeeds, as a repeated termination. Before
each try the party's expiry is checked again against the provider's clock: a
party that expired meanwhile gets the authenticator's challenge, as an expired
party does. If the provider's clock and the authenticator's disagree, that
challenge may give a misleading reason, such as an invalid rather than an
expired token; a failing provider clock is logged and skips the check for
that try. A message whose process still has a callback in flight after
`pending_callback_wait_seconds` (2 s by default; `0` waits not at all) answers
the retryable `429 service-unavailable` with `Retry-After: 1`, as does, at
once, a second message for a process that already has one waiting, or a
message of a party that already has `pending_callback_waiters_per_party` (16)
waiting in that worker. An agreement verification and a resume can wait
twice: before their checks of the agreement and the catalogue, which they
then make again, and to commit. This covers every consumer message to an
existing process: counter-request, `ACCEPTED` event, agreement verification
and termination of a negotiation; resume, suspension, completion and
termination of a transfer. Keep the bound well below the callback timeout
(20 s for the default sender), so that a consumer that sends its next message
before it answers the callback is refused in time to answer it.

An identical repeated transfer request (same party, `consumerPid`, agreement,
callback and format) answers `201` with the transfer's current state. With
automatic progression it also repeats the provider's start, which the
consumer may have lost (DSP 2025-1 asks a provider to answer a repeated
request as the first one): a transfer still `REQUESTED` is started, and a
`STARTED` one gets its `TransferStartMessage` again, built from the live
catalogue as `start_transfer` builds it. For a protected dataset the repeated
start carries a new data credential that replaces the previous one once the
consumer acknowledges it; until then both are accepted. The repeated start is
not a transition: when the consumer refuses it (for instance because it has
already received the start and only lost the `201`) or cannot be reached, the
failure is logged at `INFO`, the transfer stays `STARTED` and in sync, the
previous credential stays valid and the new one is dropped. A
repeated request for a transfer that is `SUSPENDED`, `COMPLETED`, `TERMINATED`
or out of sync is only answered: it still gets `201` with the transfer's
document, and nothing is sent.

## Deploying

A provider with an authenticator keeps its negotiations, transfers and
agreements, by default, in a `MultiprocessMemoryStateHandler`: in the memory
of a `DspStateManager` process that every worker process of the server shares.
Finalized agreements can also be kept in an *httk-store* store, which outlives
the server. Run the server inside the manager, create the agreement store in
the parent first, and build each worker's application in a factory:

```python
import uvicorn

from httk.serve.dsp import DspAgreementEntry, DspAgreementRecord, DspStateManager
from httk.store import Backend, SqlStore

AGREEMENTS = {DspAgreementEntry: DspAgreementRecord}

if __name__ == "__main__":
    SqlStore(Backend.sqlite("agreements.sqlite"), entry_records=AGREEMENTS)  # creates it
    with DspStateManager():
        uvicorn.run("my.app:create_app", factory=True, workers=4)

# my/app.py: create_app() builds the application shown above, in every worker, with
#     DspProvider(..., agreement_store=SqlStore(Backend.sqlite("agreements.sqlite"), entry_records=AGREEMENTS))
```

`examples/dsp_provider.py` and `examples/dsp_store_catalogue/server.py` run
their workers this way, without an agreement store.

### State and worker processes

- The lifespan of the application of `create_dsp_app` connects the handler to
  the manager, so it must run. Keep the server's lifespan on (uvicorn's
  default), and compose the application with `compose_asgi_apps`, which runs
  the lifespans of what it mounts; a Starlette or FastAPI `Mount` does not. A
  data plane of `create_data_plane_app` served alone never opens the handler.
- The manager runs as `python -P -m httk.serve.dsp._state_server`: `-P` keeps
  the working directory off `sys.path`, so *httk-serve* must be importable
  without it (installed, or on `PYTHONPATH`). Its private directory (`0700`,
  under the temporary directory, `TMPDIR`) holds its socket, connection key
  and the session key, each readable by the server's user only. It is removed
  when the manager stops, also when either the parent or the manager is
  killed. If both are killed at once (`SIGKILL`), the directory and its
  secrets are left behind under the temporary directory. Gunicorn is not
  supported.
- A setup that cannot work fails the startup, which makes uvicorn stop the
  whole server: no manager, a shared secret that cannot be read, a
  `SingleProcessMemoryStateHandler` in a worker of a manager (the
  `HTTK_SERVE_DSP_STATE_MANAGER` environment variable is set), an
  `AnonymousSessions` drawing its own key (the check reads
  `key_is_generated` on the provider's authenticator itself, so an
  authenticator wrapping `AnonymousSessions` must expose it, or be given the
  shared key), or a manager already holding the
  state of a provider with another `service_id`: serve each authenticated
  provider from a server of its own, with its own `DspStateManager`. These
  checks run only in the lifespan, and the single-process check only inside a
  manager: a `SingleProcessMemoryStateHandler` under `--workers N` without a
  manager is not detected, and each worker then keeps state of its own.
- After a failed startup, uvicorn with several workers exits with status 0,
  which a service manager watching the status does not see as a failure; a
  single process exits with status 3.
- A server of one process, and a provider called directly as a library
  without the application lifespan, pass
  `state=SingleProcessMemoryStateHandler()`; without the lifespan, the default
  handler refuses every call. The lifespan opens a handler passed as `state`
  but never closes it, since it may serve other providers too: its caller
  closes it. The default handler is closed when the provider's last running
  application stops.
- The process limits are shared by the workers. The callback limits
  (`callback_concurrency`, `callback_concurrency_per_host`,
  `pending_callbacks` and `pending_callbacks_per_party`; see
  [Process and callback limits](#process-and-callback-limits)) are per worker,
  so the effective bounds, also the outbound bound per callback host, are the
  limit times the number of workers. So are the waits for a callback in
  flight: each worker lets one message per process and
  `pending_callback_waiters_per_party` per party wait.

### Agreements in a store

Pass a writable *httk-store* store holding the `DspAgreementEntry` family as
`agreement_store`. Construct (or upgrade) it in the parent process before the
workers start, as above, which creates its metadata; each worker then
constructs it on the existing file, and the record table is created at the
first save.

- Only the agreements of parties that never expire (`consumer_expires_at` is
  `None`) are stored; an anonymous session's agreements are lost with it, and
  a request presenting an expiring credential never reads the store.
  Without `agreement_store`, an authenticated provider logs a warning at
  startup and at its first finalization of an agreement it would have stored.
- An agreement is stored before its finalization is sent. When the store fails
  (three tries, about 30 s apart in all), the finalization is deferred as for
  a callback sender without capacity, and finally given up: the negotiation
  stays `VERIFIED`, the failure is logged as an error, and the consumer is
  never failed for it.
- An agreement is valid once its finalization was attempted and until its
  negotiation is terminated. The live negotiation decides; once it is gone,
  after a restart or an eviction, the store does: the agreement is valid while
  a row of it exists and none is void. The consumer then requests a new
  transfer under the stored agreement, which works as before the restart. A
  store that cannot be read refuses a transfer request or a consumer's resume
  with the retryable `429 service-unavailable` and `Retry-After: 30`. An
  automatic start tries the read three times, 10 and 20 seconds apart, before
  it is deferred like a finalization.
- When a negotiation whose agreement may have been stored is terminated, each
  sweep writes a void row for it, and the negotiation is not evicted until the
  void is written. Until then, after a restart, the terminated agreement is
  still honoured; a failing void is logged as an error and written again by
  every sweep. A graceful shutdown also writes the voids due, before and
  after it drains the callbacks, within `shutdown_drain`. A finalized agreement is never voided.

### Sessions and restarts

The manager generates the `anonymous-sessions` key and shares it with every
worker, so a token issued by one worker is accepted by all. The key is lost
when the manager stops, which ends every anonymous session. To keep sessions
across restarts, keep a key of at least 32 bytes yourself and pass it as
`AnonymousSessions(key=...)` in every worker.

A full restart loses the manager's state:

| Lost | Effect | Recovery |
| --- | --- | --- |
| Open negotiations and transfers | status queries answer not found | the consumer starts again, the same answer as after termination and eviction |
| Data-credential digests | an old credential is refused | a new transfer under the stored agreement |
| Session key, unless the application supplies one | anonymous sessions and their agreements end | a new session and a new negotiation |
| Agreements of expiring parties | with an application-supplied key, sessions survive but their agreements do not | a new negotiation |
| Agreements of non-expiring parties, without an agreement store | they are no longer valid | a new negotiation |
| Agreements of non-expiring parties, with an agreement store | nothing | — |

Every anonymous session is a new party, so the per-party limits do not bound a
client that takes many sessions. A deployment that issues sessions freely
should rate-limit `POST <DSP root>/session` per client at its reverse proxy,
which alone knows the client's address.

### Worker and manager loss

- **A worker that dies** (killed, crashed, out of memory) leaves its
  automatic steps owed in the manager. The next sweep of any other worker
  (every `expiry_sweep_interval`) settles them by purpose:
  - a step it owed but had not started sending is handed over and sent by
    that worker;
  - a repeated transfer start or an expiry termination it was sending is
    released: the transfer stays started, and a later expiry run sends the
    termination again;
  - a termination it was sending leaves its process out of sync and not
    terminated;
  - any other callback it was sending (an agreement, a finalization, a
    transfer start), whose outcome is unknown, ends in a termination with code
    `callback-failed`, out of sync. An agreement whose finalization was being
    sent is then voided in the store.

  uvicorn starts a replacement worker. A worker counts as dead once
  its process has exited, which the manager sees through a `pidfd` on Linux
  (elsewhere through `os.kill(pid, 0)`, which a reused pid can fool); a
  stalled worker is not dead.
- **A worker that stops** (`limit_max_requests`, the server's shutdown)
  waits up to `shutdown_drain`, 45 s by default, for its queued and running
  callbacks, then cancels the rest and leaves them to the other
  workers' recovery. At a full shutdown nothing recovers them: they are lost
  with the state. Give the service manager a stop timeout longer than
  `shutdown_drain`. A stopping worker closes the connections it accepted but
  has not read a request from, so clients may see a dropped connection when a
  worker recycles: retry idempotent requests.
- **The manager that dies** stops the server: the parent logs it as
  critical, removes the manager's directory and sends itself `SIGTERM`, so
  uvicorn shuts the workers down and exits, with status 0 as for any stop.
  Have the service manager restart the server on every exit (systemd's
  `Restart=always`), not only on failure. A worker whose connection to the
  manager is lost logs it as critical and stops.
- **A hung manager** hangs the DSP calls of every worker: only the manager's
  exit is detected.
- **A hung store** delays finalizations and voids, and a worker's shutdown
  waits for a store write already started; reads are abandoned when their
  request is.

## Untrusted input: limits, identifiers and no echo

Every DSP request, every session request and every data-plane request is
untrusted. The provider bounds what a client can make it buffer, walk, store
or dial, and no response carries anything a client sent, with the one
exception DSP requires.

### Limits

`DspProvider(..., limits=...)` takes one optional mapping, a `DspLimits`.
Every key is optional; omitted keys keep the values of `DEFAULT_DSP_LIMITS`,
which are generous for DSP traffic (messages of a few kilobytes, nested fewer
than ten levels):

| Key | Default | Meaning |
|---|---|---|
| `request_body_bytes` | 1 MiB (1 048 576) | largest DSP request body; a larger one answers `413` |
| `json_depth` | 64 | deepest nesting of JSON arrays and objects in a DSP request body (a top-level object is depth 1); a deeper one answers `400` |
| `identifier_length` | 1024 | most characters of a `consumerPid` and an `agreementId` |
| `url_length` | 2048 | most characters of a `callbackAddress` |
| `callback_concurrency` | 32 | automatic callbacks being delivered at once, by the provider's scheduler; also the concurrent deliveries of the provider's default callback sender |
| `callback_concurrency_per_host` | 4 | automatic callbacks being delivered at once to one callback host, by the provider's scheduler; also the concurrent deliveries of the default callback sender to one host |
| `processes_per_party` | 1000 | retained negotiations and transfers of one party, in any state, terminal and finalized ones included; a creation beyond it answers `429` |
| `processes` | 100 000 | retained negotiations and transfers in total; a creation beyond it answers `429` |
| `pending_callbacks_per_party` | 16 | automatic callbacks of one party admitted and not yet delivered (waiting or being delivered); a request that would schedule one more answers `429`. Expiry terminations of one party are bounded by the same number, counted separately |
| `pending_callbacks` | 1024 | automatic callbacks admitted and not yet delivered in total; a request that would schedule one more answers `429`. Expiry terminations are bounded by the same number, counted separately |
| `pending_callback_wait_seconds` | 2 | longest wait of a consumer message for a provider callback of its process in flight (twice that for a verification or resume); a message still refused then answers `429 service-unavailable` with `Retry-After: 1`. `0` answers it at once. Keep it well below the callback timeout |
| `pending_callback_waiters_per_party` | 16 | consumer messages of one party waiting for a callback in flight, per worker; one more, or a second one for the same process, answers that retryable `429` at once |
| `terminal_retention_seconds` | 604 800 (7 days) | how long a terminated or completed process is retained after it became terminal |
| `agreement_retention_seconds` | 2 592 000 (30 days) | how long a finalized negotiation and its agreement are retained after finalization, for a party that never expires; with an agreement store, the agreement itself stays valid from the store afterwards |
| `expired_party_grace_seconds` | 3600 (1 hour) | how long the records of an expired party are retained after its expiry |

```python
from httk.serve.dsp import DspProvider, create_dsp_app

provider = DspProvider(config, store=store, authenticator=sessions, limits={"identifier_length": 256})
app = create_dsp_app(provider)
```

The provider resolves the mapping once, with the rules of
[`resolve_limits`](http/untrusted_input.md#limits): an unknown key or a
non-positive value is a `ValueError`, a value that is not an `int` (`True`
included) a `TypeError`. `provider.limits` is the resolved, read-only mapping,
holding every key. `create_dsp_app` passes its `request_body_bytes` and
`json_depth` to the shared OpenAPI adapter, whose
[request boundary](http/untrusted_input.md#the-request-boundary) answers an
oversized body or a malformed `Content-Length` with the DSP `413` or `400`
error document of the request's area, on any DSP path. The boundary sits behind
authentication: a negotiation or transfer request without a valid party, or
for another party's process, gets its `401` or `404` first. The `endpoints`
applications are served ahead of the boundary, as of authentication. The data plane serves only `GET`
and `HEAD` and reads no request body. The process, callback and retention
limits are described below, under
[Process and callback limits](#process-and-callback-limits) and
[Retention and eviction](#retention-and-eviction).

Without a `callback_sender`, the provider builds its own
`PinnedHttpsJsonPoster` with `max_concurrency=callback_concurrency` and
`max_concurrency_per_host=callback_concurrency_per_host`. The provider counts
its running `create_dsp_app` applications (their lifespans), and only when the
last one shuts down does it close that poster, putting a fresh one in its
place so that a restarted application still delivers; a delivery in flight
through one application is not cut off when another application of the same
provider shuts down. A caller-supplied `callback_sender` is used as given: no
limit is injected into it, and it is never closed by the provider; the
provider's scheduler still bounds the automatic callbacks it is given.

### Consumer identifiers

A `consumerPid` and an `agreementId` must be non-empty, at most
`identifier_length` characters (checked before anything else), and consist
only of visible ASCII (`0x21` to `0x7E`): no whitespace, no control,
bidirectional-override or other non-ASCII characters (the rule of
{py:func}`~httk.serve.http.identifiers.is_visible_ascii_identifier`). Otherwise the request
answers `400 invalid-message` with a fixed reason that names the field, never
its value, and nothing is created. DSP 2025-1 process identifiers are strings,
typically URNs such as the `urn:uuid:` values the Eclipse TCK sends, so
ordinary identifiers are unaffected. *Accepted limitation:* an IRI with
non-ASCII characters cannot be used as a process identifier; a consumer can
percent-encode it. The party identifier an authenticator returns obeys the
same character rule with a fixed bound of 4096 characters, independent of
`identifier_length`, so tightening the limit on message identifiers never
breaks authenticated parties; a party outside it is an authenticator bug,
answered `500` and logged. Log records quote every identifier, party and URL they mention
(`%r`), so none can forge a log line.

### Callback addresses

A `callbackAddress` is admitted, before anything is created, only when it is at
most `url_length` characters; an absolute `https` URL with a host, a port in
`1..65535` if given (an empty port, as in `https://host:/`, is refused), no
userinfo, and no query or fragment, not even an empty one; and passes
{py:func}`~httk.serve.http.webhook.check_callback_url`, the parse of the
callback poster without any name resolution (IDNA host, ASCII path, no spaces
or control characters). A host that is an IP
address literal must pass the poster's
[address policy](http/webhooks.md#address-policy), so private, loopback,
link-local, NAT64 and other rejected literals are refused. The names
`localhost` and `*.localhost`, and hosts made only of digits, dots and `0x`
hexadecimal parts, which C resolvers read as IPv4 addresses (`2130706433`,
`0x7f000001`, `127.1`), are refused too. A refused address answers `400
invalid-callback` with one fixed reason for every refusal.

A host name is not resolved at admission: one that resolves to a rejected
address is refused when a callback is sent, by the default sender's resolution
policy, and the delivery fails like any other. A caller-supplied
`callback_sender` applies its own policy. `DspProvider(...,
allow_private_callback_addresses=True)` admits private and loopback literals,
`localhost` and numeric hosts, and lets the default sender dial private
addresses; it exists for tests and closed networks, such as the Eclipse TCK
fixture, whose callback listener is `https://localhost:8443`.

### No echo

No DSP, session or data-plane response contains a value taken from the
request (path, query, headers or body), not even escaped: a crafted link must
not make the provider's response carry text that a reader would attribute to
the provider's operator.

- Every error `reason` is fixed server text. It may name a field, never a
  value, a dataset identifier, a format, a filter, a URL or exception text.
  The dataset `404` does not name the dataset.
- In a negotiation or transfer error document, `providerPid` and
  `consumerPid` are the identifiers stored on the authenticated party's own
  process that the path addresses, once the gate has resolved it as the
  party's own; otherwise both are `""`. This covers the gate's `401` and
  `400`, the uniform `404`, schema and size errors, `405`, `500` and every
  error raised by an operation. Route segments, message members and other
  parties' processes are never echoed.
- Success documents carry only server data: the catalogue, process states,
  server-generated `providerPid` values and agreements equal to the provider's
  own offer, with the party as `assignee`. A `callbackAddress`, the offer of a
  request, a `format` or a `filter` is never returned.
- *The single exception*, which DSP requires: the `consumerPid` a party chose
  appears in the documents of that party's own processes, success and error.
  Another party never sees it, since every process path first resolves the
  process as the authenticated party's own, and neither does a request that
  failed before its party's own process was resolved. The identifier syntax
  above keeps it to bounded visible ASCII.
- The session endpoint and the data plane answer with fixed documents and
  headers only.

`debug=True` makes Starlette render request data in its error page; it is for
local development only.

### Process and callback limits

Every process a party creates is retained, and every automatic callback it
causes is sent by the provider, so both are bounded per party and in total.
A refused request answers `429` with the DSP error document of its area, a
fixed reason, `providerPid` and `consumerPid` only of the party's own process
(otherwise `""`), and `Retry-After: 30` (`Retry-After: 1` for a callback in
flight, below); it stores and schedules nothing.

- **Processes.** `negotiations/request` and a `transfers/request` for a new
  transfer are refused with code `too-many-processes` when the party already
  holds `processes_per_party` retained processes (negotiations and transfers,
  in any state) or the provider holds `processes`. Terminal processes and
  finalized negotiations count until they are evicted (see
  [Retention and eviction](#retention-and-eviction)), so a party that
  finalizes many agreements reaches its limit until they expire or are
  evicted. An identical repeated transfer request is not a new process and is
  never refused for this.
- **Pending callbacks.** With automatic progression, a request that would
  schedule an automatic callback is refused with code `too-many-callbacks`
  when the party already has `pending_callbacks_per_party` callbacks pending
  (admitted and not yet delivered) or the provider has `pending_callbacks`.
  Three requests schedule one: `negotiations/request` (the agreement),
  `negotiations/{providerPid}/agreement/verification` (the finalization) and
  `transfers/request` (the start), including an identical repeated transfer
  request that is answered with the provider's start again; such a refused
  repetition changes nothing and sends nothing, exactly as if no start had
  been due. A repetition while the transfer's start is still waiting or being
  sent schedules nothing more and needs no admission. The admission is taken atomically with the state change it
  follows, so a refused request leaves the process as it was. Every other
  consumer message (a counter-request, an `ACCEPTED` event, a resume,
  suspension, completion or termination) schedules nothing and is never
  refused for these limits; a resume also answers `429 service-unavailable`
  when the [agreement store](#agreements-in-a-store) cannot be read.
- **Callbacks in flight.** Any consumer message to an existing process
  answers `429 service-unavailable` with `Retry-After: 1` when a provider
  callback of the process is still in flight after
  `pending_callback_wait_seconds`, or at once when the process already has a
  message waiting in that worker, or the party
  `pending_callback_waiters_per_party` (see
  [Provider modes and consumer identity](#provider-modes-and-consumer-identity)).

Automatic callbacks are delivered by a scheduler that the provider owns:
pending callbacks wait in one queue per party, and whenever one of the
`callback_concurrency` delivery slots is free, the next party in turn that has
a callback able to start sends its oldest such callback. A callback can start
when fewer than `callback_concurrency_per_host` callbacks are being delivered
to its callback host (the lowercase host name or address literal, the key
`httk.serve.http.webhook.callback_host` returns, as the default sender counts
it) and, for a background delivery (see below), when a background slot is
free; and when no older callback of the same process still waits. The
callbacks of one process thus keep their order, while a callback that cannot
start does not hold up its party's callbacks of other processes. A party with
none that can start is passed over, keeping its order, and moves behind the
others, so that free slots go to callbacks that can proceed. Finding a party's
callback scans its queue, which holds at most its pending callbacks
(`pending_callbacks_per_party`) and its background deliveries. Since the scheduler keeps to the
default sender's per-host and total bounds, a scheduled callback never waits
inside the default sender, and a party that fills its queue with callbacks to
a host that answers slowly (or never) occupies at most
`callback_concurrency_per_host` slots, not the provider's.

The provider also sends terminations on its own: those of expired consumers'
processes (see [Expired consumers](#expired-consumers)) and the termination
that follows a failed callback (code `callback-failed`). These *background*
deliveries wait in their party's queue too, but are counted apart from the
consumers' callbacks, so that they never make a consumer's request answer
`429`, and at most half of the delivery slots (at least one) deliver them at
once. The other slots are left to consumers' callbacks, including those of a
party whose own termination waits for a background slot; with
`callback_concurrency` 1, background deliveries and consumers' callbacks take
turns. `terminate_expired()`
takes an expired process only while fewer than `pending_callbacks` background
deliveries are pending, and fewer than `pending_callbacks_per_party` of its
party; a later run takes the rest. The termination after a failed callback
is never refused: it is queued as a delivery of its own, behind the party's
other callbacks, instead of holding the failed callback's slot for a second
delivery, so the background count can exceed its bounds only by such
terminations, of which there are at most as many as consumers' callbacks.

When a callback sender raises `CallbackCapacityError` (the default sender
never does: it is built with `queue_timeout=None`, so it waits for its slots),
the callback was not attempted, which is not the consumer's fault: it goes to
the back of its party's queue, at most three times, and is then given up and
logged as a warning, leaving the process in its state, in sync and not
terminated. A repeated transfer start is queued again in the same way.

*Accepted limitation:* parties still share the global capacity, and every
anonymous session is a new party. A delivery of the default sender holds its
slot for at most `2 × total_timeout` (two attempts of at most `total_timeout`,
20 seconds by default, each), and each slot that frees goes to the next party
in turn that can proceed. A party's oldest callback to a host that no other
party's callbacks are using therefore starts at once when a slot is free, and
otherwise within `⌈P / callback_concurrency⌉ × 2 × total_timeout`, where `P`
is the number of parties with waiting callbacks; its `k`-th waiting callback
within `k` times that. With the defaults, a handful of flooding sessions do not
delay it at all unless they use many host names; `P` itself is bounded only by
the pending limits, so in the worst case (1024 sessions with one waiting
callback each, every one to a different host that never answers) it waits
about `32 × 40` seconds, about 21 minutes. Callbacks to a host other parties
also use wait for that host's slots as well. The default sender keeps a host's
slot while a timed-out name resolution of it still runs in the resolver thread
(see [Capacity and timeouts](http/webhooks.md#capacity-and-timeouts)), so a
callback to that host can also wait for the system resolver to return. A provider method called directly
(such as `send_offer()`) is not scheduled and uses the default sender's slots
alongside the scheduler. A deployment that issues sessions freely should
rate-limit session issuance at its reverse proxy (see
[Sessions and restarts](#sessions-and-restarts)).

### Retention and eviction

Process state is in memory only: a restart loses every process, and every
agreement not kept in an [agreement store](#agreements-in-a-store) (see
[Sessions and restarts](#sessions-and-restarts)). Each run of the expiry sweep (see
[Expired consumers](#expired-consumers)) also calls
`DspProvider.evict_records()`, which evicts, by the provider's `utc_clock`:

1. every process of a consumer that expired at least
   `expired_party_grace_seconds` ago, in any state, with its agreements and
   data credentials; its waiting automatic callbacks are dropped and its
   running ones cancelled first, since the party can no longer authenticate;
2. a terminated negotiation, and a completed or terminated transfer, terminal
   for at least `terminal_retention_seconds`;
3. a finalized negotiation and its agreement as soon as its consumer has
   expired, or, for a consumer that never expires, finalized for at least
   `agreement_retention_seconds`. A finalized negotiation of a consumer that
   has not expired yet is kept. With an agreement store, an evicted agreement
   of a consumer that never expires stays valid from the store, so this rule
   and `agreement_retention_seconds` bound only its negotiation's record, not
   the agreement's life.

Rules 2 and 3 never evict a process with a callback reserved, waiting or being
delivered, nor a finalized negotiation whose agreement a transfer that is not
terminal still uses, nor a terminated negotiation whose agreement's void is
still due in the agreement store. Before the grace period of rule 1 ends, an expired
party's open processes are kept, so that their terminations can be sent.
Eviction removes a
process together with every index entry pointing at it: its agreement, its
consumer process identifier entry and its current and pending data credentials.
Afterwards the evicted process answers the uniform `404`, a transfer request
naming an evicted agreement answers the `404` of an unknown agreement, and a
data credential of an evicted transfer answers the data plane's uniform `401`.
The consumer process identifier of an evicted transfer goes with it, so a
repeated transfer request after the eviction is a new request: it creates a new
transfer, with a new `providerPid`, and gets a new start.

Records store `terminal_at`, the time they became terminal by the provider's
`utc_clock`, read before the process settles. A clock that fails then does not keep the process from
settling: the failure is logged as an error and `terminal_at` is left unset,
and the next `evict_records()` sets it to its own time, from which the process
is retained as usual. `evict_records()` finds and evicts the records of rule 1
in one step, after dropping their waiting callbacks, so none gets a new
callback in between. A process whose callback is still held for the response
that admitted it (the response has not been sent yet) is kept, and evicted by
a later run.

## Protected datasets and the data plane

A dataset can be obtainable only through a transfer at this provider: publish
it with `access_service_id` set to the provider's own `service_id`, and with
an `access_url` at which the provider's data plane serves its file. Its
distribution then has no `dcat:downloadURL`, only that `dcat:accessURL`, and
the provider's access service lists it in `dcat:servesDataset` like every
dataset served here. Only a provider with an authenticator accepts such a
publication, its media type must be an IANA media-type IRI
(`https://www.iana.org/assignments/media-types/<type>/<subtype>`); otherwise
the catalogue snapshot fails with `ValueError`. Any other `access_service_id`
names another connector, see
[Datasets held at another connector](#datasets-held-at-another-connector).
A published catalogue service without explicit
`serves_dataset_ids` serves only the directly downloadable datasets. The
catalogue service that qualifies for `dcat_ap_content_negotiation` must still
serve every catalogue dataset, so with protected datasets it lists them all
explicitly in `serves_dataset_ids`.

`access_service_id` and `license` are new fields of the stored publication
record. A publication store saved before them refuses to reopen, also with
`upgrade=True`, and must be rebuilt from its publications: the store accepts
an added field as an upgrade only when it is excluded from content identity
(`IdentitySkip` or `IdentitySkipWhenNone`), and both deliberately take part in
it, since a protected and a plain publication of one dataset, or two
publications under different licences, are different content that skipping
them would merge.

```python
from pathlib import Path

from httk.serve import ASGIAppMount, compose_asgi_apps
from httk.serve.dsp import DspDatasetPublication, create_data_plane_app

secret = DspDatasetPublication(
    dataset=Dataset(
        id="https://provider.example/datasets/secret",
        title="Negotiated-access dataset",
        description="Obtained only through a transfer at this provider.",
        publisher_id="https://provider.example/participants/provider",
        publisher_name="Provider",
        distributions=(DatasetDistribution(access_url="/data/secret.csv"),),
    ),
    access_service_id=config.service_id,
)
app = compose_asgi_apps([
    ASGIAppMount("/data", create_data_plane_app(provider, {
        "/secret.csv": ("https://provider.example/datasets/secret", Path("secret.csv")),
    })),
    ASGIAppMount("/dsp", create_dsp_app(provider, endpoints={"session": session_app})),
])
```

`create_data_plane_app(provider, files)` maps each mount-relative request
path (such as `/secret.csv`) to the identifier of the dataset it belongs to
and the file served. Mount it so that each protected `access_url`, resolved
against `public_base_url`, is its mount point followed by its path. Requests
are matched exactly; there is no directory listing and no path resolution.

Each provider start of a transfer of a protected dataset, including a provider
resume and a repeated start for a replayed request, mints a new credential
(`secrets.token_urlsafe(32)`) and sends it in the data address as DSP 2025-1
endpoint properties:

```json
{"@type": "DataAddress", "endpointType": "https://w3id.org/idsa/v4.1/HTTP",
 "endpoint": "https://provider.example/data/secret.csv",
 "endpointProperties": [
   {"@type": "EndpointProperty", "name": "authorization", "value": "<credential>"},
   {"@type": "EndpointProperty", "name": "authType", "value": "bearer"}]}
```

Only the credential's SHA-256 digest is kept, on the transfer. A new
credential replaces the previous one once the consumer acknowledges its
start, and is dropped if the start is not delivered. The consumer
pulls the file with `Authorization: Bearer <credential>`.
`DspProvider.authorize_data_access` accepts the credential only while all of
these hold:

- the transfer is `STARTED`, or the start carrying this credential is still
  being delivered (during a repeated start, the previous credential as well);
- no provider suspension, completion or termination is being delivered;
- the transfer is not out of sync after an undelivered callback;
- the provider's clock is before the consumer's `consumer_expires_at`;
- the agreement is finalized and its target is the requested dataset;
- that dataset is still served here, in the transfer's format, and still
  protected.

Nothing is revoked explicitly: suspension, completion and termination (the
provider's from the moment they are initiated), expiry, an undelivered or
cancelled callback, an acknowledged newer start and a change of the
publication end the access as they happen, and a consumer resume after a
suspension restores it. A first start or provider resume whose delivery fails
or is cancelled leaves the transfer out of sync, and its credential is
dropped, so it never grants anything.

The data plane is not a DSP endpoint. It answers `GET` and `HEAD` with the
whole regular file (`Range` is ignored), exactly the media type named by the
distribution's IANA media-type IRI as its `Content-Type`, and
answers every failure as an RFC 6750 protected resource with a `Bearer`
challenge of realm `DATA_PLANE_REALM`
(`https://schemas.httk.org/protocols/dsp-data-plane`):

- other methods: `405` with `Allow: GET, HEAD`, before any authentication;
- no `Authorization`, or another scheme: `401` with the bare challenge;
- more than one `Authorization`, or `Bearer` without a credential: `400`
  `invalid_request`;
- a credential not accepted for the path, for whatever reason, including an
  unknown path: the same `401` `invalid_token`, so that the answer reveals
  neither why nor which files exist;
- a mapped file that is missing or not a regular file, or any other failure
  before the response starts: a JSON `500`. A file that disappears or fails
  after the headers were sent ends the response early.

Every response carries `Cache-Control: no-store`, and a WebSocket connection
is closed at once with code `1008`.

## Datasets held at another connector

A catalogue can also list a dataset that another DSP connector holds and
negotiates: publish it with `access_service_id` naming a catalogue `Service`
published in the same source. That service must conform to the DSP 2025-1
specification, that is its `conforms_to` holds one of
`DSP_2025_1_SPECIFICATIONS` (the `2025-1`, `2025-1-err1` and `2025-1-err2`
specification IRIs), it must list the dataset explicitly in
`serves_dataset_ids`, and the publication's `access_url` must be the service's
`endpoint_url`, which must not be this provider's connector root
(`public_base_url` plus `dsp_mount`) or lie below it. Otherwise the catalogue
snapshot fails with `ValueError`.

```python
from httk.serve.dsp import DSP_2025_1_SPECIFICATION

store.save(DspPublicationRecord(service=Service(
    id="https://partner.example/services/dsp",
    title="Partner connector",
    endpoint_url="https://partner.example/dsp/2025-1",
    conforms_to=(DSP_2025_1_SPECIFICATION,),
    serves_dataset_ids=("https://provider.example/datasets/held",),
)))
store.save(DspPublicationRecord(dataset=DspDatasetPublication(
    dataset=Dataset(
        id="https://provider.example/datasets/held",
        title="Held elsewhere",
        description="Negotiated at the partner connector.",
        publisher_id="https://provider.example/participants/provider",
        publisher_name="Provider",
        distributions=(DatasetDistribution(
            access_url="https://partner.example/dsp/2025-1",
            format_iri="http://publications.europa.eu/resource/authority/file-type/CSV",
            media_type_iri="https://www.iana.org/assignments/media-types/text/csv",
        ),),
    ),
    access_service_id="https://partner.example/services/dsp",
)))
```

The distribution has no `dcat:downloadURL`; its `dcat:accessURL` is the
connector's endpoint, and its `accessService` is that service, embedded exactly
as it appears in the catalogue's `service` array. The provider's own access
service lists in `dcat:servesDataset` only the datasets served here, directly
or through it, never a held one. This provider refuses an
offer for a held dataset with `400 invalid-offer` ("offer is negotiated at the
dataset's own access service, not at this connector"), so no agreement for it
arises here. A dataset that moves to another connector after an agreement was
made here is no longer served: its transfer request answers
`400 invalid-agreement`, a start or resume is refused the same way, and the
data plane never grants it. A catalogue-only provider can list held datasets
too.

A catalogue may also be an index that lists only datasets held elsewhere, for
example after the last own dataset is withdrawn from a live store. Its own
access service then lists no served datasets: `dcat:servesDataset` is omitted,
as it is for any catalogue service that serves none. Such a source serves
nothing here, so negotiation, transfer and data-plane requests answer their
DSP errors (an offer is `400 invalid-offer`) and the data plane its uniform
`401`. With `dcat_ap_content_negotiation`, the qualifying companion service
must list the held datasets explicitly, since by default a companion serves
only directly downloadable datasets, of which an index has none.

## Expired consumers

A party whose authentication has expired can no longer reach its processes, so
the provider ends them. `DspProvider.terminate_expired()` terminates, as the
provider, every negotiation and transfer that is not terminal, has no callback
in flight, and whose `consumer_expires_at` is at or before the provider's
`utc_clock`. Each gets a termination callback with code
`authorization-expired`, sent by the provider's callback scheduler in the
expired party's queue as a background delivery (see
[Process and callback limits](#process-and-callback-limits)), so that the
callbacks of live parties keep their turn and their admission. One run takes
at most `pending_callbacks_per_party` processes of a party and
`pending_callbacks` in total, counting the terminations still pending from
earlier runs, transfers first; later runs take the rest, and the records of
the party are evicted in any case once its grace period ends. When that callback fails or is
cancelled at shutdown, also while it still waits, the process is still
`TERMINATED`, recorded as out of sync; when the sender repeatedly has no
capacity, the termination is given up in sync and a later run starts it again.
Finalized negotiations and their agreements stay until they are evicted (see
[Retention and eviction](#retention-and-eviction)), but their party can no
longer use them; transfers under them are terminated like any other. A process
skipped for a callback in flight is handled by a later run. Processes created
without an expiry never expire. A termination the consumer was not told of is
logged as a warning.

The sweep relies on the authenticator's contract that
`AuthenticatedParty.expires_at` is final for the party (see
{py:class}`~httk.serve.dsp.authentication.AuthenticatedParty`). A custom
authenticator must not report the expiry of one renewable credential, or the
party's processes are terminated while it can still authenticate.

`DspProvider.sweep_expired()` runs `evict_records()` and then
`terminate_expired()` every `expiry_sweep_interval` (a positive `timedelta`,
one minute by default), logging a failing run of either and continuing. In provider mode the lifespan of
`create_dsp_app` runs the sweep while the application runs and stops it at
shutdown; any application's shutdown also cancels the provider's pending
automatic callbacks. Two applications created for one provider run two sweeps, which is
harmless.

`terminate_expired()` reserves every termination it takes at once, before any
waits for a delivery slot. With many expired processes, a request for a process
whose termination is still waiting therefore waits for it, and is refused as
its expired party is, with the authenticator's challenge, once the provider's
clock has passed the party's expiry; `400 invalid-transition` once the
termination has been sent. Its party can no longer authenticate by then, unless
the authenticator and the provider disagree on the time. To keep them agreeing,
give both the same clock:

```python
sessions = AnonymousSessions(key=key, clock=clock)
provider = DspProvider(config, store=store, authenticator=sessions, utc_clock=sessions.clock)
```

## Replaceable catalogue policy

`DspProvider` keeps storage access, DSP message validation, negotiation and
transfer state, callbacks, and data-address handling fixed. The outbound
callback transport is the generic `httk.serve.http.webhook` implementation
(`PinnedHttpsJsonPoster` and `deliver_with_retries`), retained under the
DSP-facing names `DefaultCallbackSender` and `callback_url`. Applications that
are developing a stricter publication profile can replace only the catalogue
requirements and projections through the public `DspCataloguePolicy` contract:

```python
provider = DspProvider(
    config,
    store=store,
    catalogue_policy=ProjectCataloguePolicy(),
)
```

The policy receives the current `DspPublicationRecord` values whenever a live
snapshot is requested, together with `dsp_conformant`, which is true for an
identity-bound provider whose access service may claim the DSP specification. It builds the public `CatalogueProfile`, validates
profile-specific catalogue-request constraints, serializes catalogues,
datasets, and offers, and selects the ordinary or alternate catalogue
representation. `DspCatalogueRepresentation` carries the selected media type,
projection flag, and additional HTTP headers. The media type must correspond
to a response declared by the packaged DSP OpenAPI contract.

`MinimalDspCataloguePolicy` is the default and preserves the feature set
described on this page. A standards prototype should implement the protocol
independently rather than subclassing this default, so its normative decisions
remain visible and cannot change when the built-in minimal profile evolves.
The lower-level policy does not replace DSP routing, schemas, error documents,
or process state machines.

## Catalogue pages

`DspProviderConfig.page_size` sets how many datasets one catalogue response
holds; `None`, the default, answers every catalogue request with the complete
catalogue on one page. Every catalogue response carries a weak `ETag`, the
fingerprint of the complete DSP catalogue snapshot
(`catalogue_fingerprint`: the first 32 hexadecimal digits of the SHA-256 of its
canonical JSON), shared by both representations of one snapshot. A paged
response carries an RFC 8288 `Link` field with absolute `next` and `previous`
references, for example

```text
Link: <https://provider.example/dsp/2025-1/catalog/request?page=1&snapshot=3f…>; rel="next"
```

built from `public_base_url` and `dsp_mount`, so they stay correct behind a
mount. A client follows a reference by POSTing the same catalogue request to
it. Only the top-level `dataset` array differs between pages. The `snapshot`
pins the reference to the snapshot it came from: once a publication changes,
it answers the DSP `404 not-found` error, as does a malformed page number
(anything but a canonical non-negative decimal), a page past the last, or a
`page` without `snapshot` or vice versa; the client then starts again from the
first page. A page reference carries each parameter once, as the `Link`
references do; repeated `page` or `snapshot` parameters are not supported (the
last value is used). A request without either parameter gets the first page of the
current snapshot. Every page rebuilds and fingerprints the complete snapshot,
which is fine for catalogues of moderate size. Dataset requests
(`GET /dsp/2025-1/catalog/datasets/{id}`) are not paged.

## Representations

Every DSP Distribution uses its full EU File Type IRI as both its DSP transfer
format and its DCAT `dct:format` resource. CSV and JSON therefore have distinct
transfer values. `dcat:mediaType`, direct access and download URLs (no
download URL for a protected or held dataset), explicitly typed byte size,
SPDX SHA-256 metadata, and the licence are included in the common payload. A
publication's optional `license`, an absolute IRI, is published as
`dct:license` (a `dct:LicenseDocument`) on its distribution; without one the
distribution states no licence.

Ordinary catalogue requests use `application/json` and the protected DSP
context. When `dcat_ap_content_negotiation=True`, an explicit
`Accept: application/ld+json` on the same POST returns the same common JSON
value with an owned context and the profiled DCAT-AP media type. A generic
JSON-LD GET application can expose that same live document independently. It
handles GET/HEAD, JSON-LD content acceptance, ETags, caching, CORS, and an
optional profile link, but does not define discovery or claim conformance to a
retrieval protocol.

`DspDatasetPublication` is the DSP offer envelope around one neutral
`Dataset`. The dataset must contain exactly one `DatasetDistribution` with an
absolute HTTPS access URL. It never opens, measures, or hashes a local file.
Size and digest are publisher-supplied distribution metadata. `.csv` and
`.json` infer the authoritative EU File Type and IANA media-type IRIs; other
representations require `format_iri` and `media_type_iri` explicitly on the
distribution.

The package vendors pinned DSP schemas, DCAT-AP 3.0.1 SHACL material, EU
CSV/JSON vocabulary concepts, and the SPDX ontology with provenance and
integrity hashes. The complete runnable examples are
`examples/dsp_provider.py` and `examples/dsp_store_catalogue/`, both serving
anonymous sessions at `/dsp/session`.
