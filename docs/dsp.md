# DSP minimal and DCAT-AP minimal public catalogues

`httk.serve.dsp` implements a DSP 2025-1 minimal public-catalogue feature set.
Publications can be declared inline or stored under the non-OPTIMADE
`DspPublicationEntry` family. Negotiation and transfer state remains in
memory, while every catalogue request reads a fresh snapshot from the
caller-owned store. A provider is either catalogue-only or, given a consumer
authenticator, also negotiates and transfers on behalf of authenticated
parties; see [Provider modes and consumer identity](#provider-modes-and-consumer-identity).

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
from httk.serve.dsp import DspProvider, create_dsp_app
from httk.serve.http import AnonymousSessions, create_anonymous_session_app

sessions = AnonymousSessions()
provider = DspProvider(config, store=store, authenticator=sessions)
app = create_dsp_app(provider, endpoints={"session": create_anonymous_session_app(sessions)})
```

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
  application was created with `debug=True`.

A request that reaches no operation also gets a DSP JSON error document of its
path's area: an unrouted path `404` (trailing-slash variants of routes are not
redirected), an unsupported method `405` with a sorted `Allow` header (`POST`
on the two creation paths), and an unexpected failure anywhere in the
application, the authentication included, a `500` with code `internal-error`
and no detail, unless the application was created with `debug=True`; the
exception is re-raised to the server, which logs it. Under the negotiation and
transfer areas these are the uniform not-found document or documents with an
empty `consumerPid`, with `Cache-Control: no-store`. A decoded path containing a C0 control
character or DEL answers the `404` before routing, authentication and the
`endpoints` applications, since Starlette's route patterns would otherwise
admit a final newline. A path with a newline before its end never reaches a
mounted DSP application; the composing parent answers its own `404`. The
composing parent also answers its other own, non-DSP responses outside the DSP
application, such as a `307` redirect from the bare mount root (`/dsp` to
`/dsp/`) and plain-text `404`s for paths that reach no mount.

DSP 2025-1 requires `404` when "the client is not authorized". `httk.serve.dsp`
reads that as covering authorization, which processes an identified party may
reach, and answers authentication failures with RFC 6750 `401` and `400`
instead, so that a client can tell a missing or expired token from a foreign
process. The `401` and `400` bodies are still schema-valid DSP error documents
of the addressed area, with an empty `consumerPid`, and the packaged OpenAPI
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

## Expired consumers

A party whose authentication has expired can no longer reach its processes, so
the provider ends them. `DspProvider.terminate_expired()` terminates, as the
provider, every negotiation and transfer that is not terminal, has no callback
in flight, and whose `consumer_expires_at` is at or before the provider's
`utc_clock`. Each gets a termination callback with code
`authorization-expired`, at most four at a time, so that the callbacks of live
processes keep their capacity. When that callback fails or is cancelled at
shutdown, the process is still `TERMINATED`, recorded as out of sync. Finalized
negotiations and their agreements stay, but their party can no longer use
them; transfers under them are terminated like any other. A process skipped for
a callback in flight is handled by a later run. Processes created without an
expiry never expire. A process another transition settled first is logged at
`INFO`, and a termination the consumer was not told of as a warning.

The sweep relies on the authenticator's contract that
`AuthenticatedParty.expires_at` is final for the party (see
{py:class}`~httk.serve.dsp.authentication.AuthenticatedParty`). A custom
authenticator must not report the expiry of one renewable credential, or the
party's processes are terminated while it can still authenticate.

`DspProvider.sweep_expired()` runs `terminate_expired()` every
`expiry_sweep_interval` (a positive `timedelta`, one minute by default),
logging a failing run and continuing. In provider mode the lifespan of
`create_dsp_app` runs the sweep while the application runs and stops it at
shutdown. Two applications created for one provider run two sweeps, which is
harmless.

Each termination is reserved before it waits for one of the four delivery
slots. With many expired processes, a request for a process whose termination
is still waiting therefore answers `400 invalid-transition` until the
termination has been sent. Its party can no longer authenticate by then, unless
the authenticator and the provider disagree on the time. To keep them agreeing,
give both the same clock:

```python
sessions = AnonymousSessions(clock=clock)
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

## Representations

Every DSP Distribution uses its full EU File Type IRI as both its DSP transfer
format and its DCAT `dct:format` resource. CSV and JSON therefore have distinct
transfer values. `dcat:mediaType`, direct access and download URLs, explicitly
typed byte size, and SPDX SHA-256 metadata are included in the common payload.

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
