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
application, such as plain-text `404`s for the bare mount root (`/dsp`, which
is not redirected to `/dsp/`) and for paths that reach no mount.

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
