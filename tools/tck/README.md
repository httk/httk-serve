# Eclipse DSP TCK selection

`make validate` runs unchanged tests of the Eclipse Dataspace Protocol TCK, from
the image pinned in `run.sh`, against an `httk.serve.dsp` provider. It is not part
of `make ci`. `DspTck.java` uses the TCK's JUnit discovery filter to select the IDs
in `scenarios.txt` **before execution**. Failures are never removed from a
report. `DspTck.java` rejects an empty or duplicate selection and requires each
selected ID to discover exactly one test and pass it, so missing, disabled,
aborted, and failed tests all count as failed. `tools/check_tck_report.py` then
cross-checks the launcher's console summary independently of its exit code: it
requires one complete summary with no failures whose passed count equals the
number of selected scenarios, which `run.sh` passes to it.

The TCK validates the provider role of a `DspProvider` in provider mode: an
`AnonymousSessions` authenticator binds every negotiation and transfer to the
session presenting the token, and `automatic_progression` sends the agreement,
finalization and transfer start without operator action (see `docs/dsp.md`). The
selection follows DSP 2025-1 sections 4 to 6 (version discovery and the
catalogue), 7 and 8 (contract negotiation) and 9 and 10 (transfer process):

| Scenarios | Required behavior |
| --- | --- |
| `MET:01-01`, `CAT:01-01`–`03` | Discovery, catalogue, dataset retrieval and unknown dataset |
| `CN:01-04` | Direct agreement → verification → finalization |
| `CN:02-02`, `CN:02-03` | Consumer termination before/after agreement |
| `CN:03-01` | Reject termination of finalized negotiation |
| `TP:02-01`–`03`, `TP:02-05` | Consumer termination, completion, suspension and termination before start |
| `TP:03-01`–`06` | Invalid transitions from requested, suspended and terminated states |

Excluded scenarios and reasons:

- All `CN_C` and `TP_C`: consumer-role tests; `httk.serve.dsp` implements only
  the provider role.
- Negotiation scenarios involving offers/counter-offers: the negotiation state
  machine (section 7) lets a provider answer a contract request with an
  agreement directly, which is what automatic progression does. Provider offers
  are only sent through `send_offer`, outside automatic progression.
- `CN:02-01`, `CN:02-07`, and `TP:01-*`: require the provider to spontaneously
  choose termination, suspension or completion at specific test-script moments.
  The provider handles these transitions correctly, but choosing them is
  business policy of the application driving it, not protocol behavior, and
  does not occur on the automatic happy path.
- `TP:02-04`: upstream disables its consumer-resume scenario in the pinned
  image, so this selection does not claim coverage of consumer resume. Likewise,
  authentication failures, offer validation, the data plane, idempotency,
  callback failures, and DCAT-AP constraints are covered by the module's own
  tests.

This is a reviewed subset of Eclipse DSP tests, not full DSP certification or
an exhaustive conformance suite. Review this manifest when the provider or the
pinned image changes; do not drop scenarios to accommodate failures.

## Fixtures and transport

`server.py` is a validation-only fixture built from the public API: a
`DspProvider` with inline publications of one public CSV dataset (served by
`create_file_map_app` at `/files`) and one negotiated-access CSV dataset (served
by `create_data_plane_app` at `/data`), an `AnonymousSessions` authenticator,
`create_dsp_app(..., endpoints={"session": create_anonymous_session_app(sessions)})`
at `/dsp`, all composed with `compose_asgi_apps`. Identifiers are
`https://localhost:8000/...` IRIs. The provider is created with
`allow_private_callback_addresses=True`, so it admits the TCK's loopback
`callbackAddress`, and callbacks use `PinnedHttpsJsonPoster` with private
addresses allowed; only callbacks to `https://localhost:8443/` are sent, and
certificate verification stays enabled against this run's certificate.

Before tests start, the fixture issues one anonymous session token from its own
session issuer (with its default random per-process key) and writes
`Bearer <token>` as `dataspacetck.dsp.connector.http.headers.authorization` in
the generated configuration, replacing the `{}` placeholder in the repository's
`tck.properties`. The pinned TCK sends that value as the `Authorization` header
of every request to the provider; it has no scenarios with missing or wrong
tokens and does not check headers on the callbacks it receives. The fixture then
prepares a finalized agreement, negotiated by that same session, through the
provider's real negotiation methods with a callback sink. Its actual identifier
and the published dataset/offer/format populate the transfer configuration. This
is fixture preparation, not a substitute for negotiation validation: selected
CN tests negotiate independently against Eclipse with real HTTPS callbacks.

The fixture also exposes a test control route, `POST /_tck/scenario/<id>`, that
sets the provider's `automatic_progression` attribute before each scenario. Four
scenarios inspect `REQUESTED` before a callback; those hold progression. All
other scenarios use normal automatic agreement/finalization/start. No protocol
request, response, assertion, or state-transition rule is rewritten. The control
route exists only in this fixture, which listens on loopback only.

The provider listens with TLS on loopback port 8000. The Java launcher
terminates callback TLS on 8443 and forwards requests to Eclipse's HTTP listener
on 8083. Both peers trust the short-lived certificate generated for this run.
No public ports or external credentials are needed. Runtime configuration, the
image digest and logs stay in `build/tck`. The workflow uploads the logs, a
copy of the generated configuration with the session token replaced by
`<redacted>` (`tck.properties.redacted`) and the selection manifest; neither
keys nor the token are artifacts.

## Runners

Both runners need Linux, Python with this repository installed, `openssl`,
`keytool`, `curl` and `timeout`. `TCK_RUNNER` selects one; by default `docker`
when Docker is on `PATH`, otherwise `local`.

- **`docker`** (the `validate.yml` workflow, manual dispatch only): pulls the
  pinned `eclipsedataspacetck/dsp-tck-runtime` image from Docker Hub, compiles
  `DspTck.java` with the host `javac` (JDK 17 or later) against the image's
  `/app/tck-runtime.jar`, and runs it in the image's JVM with host networking,
  so that loopback is shared.
- **`local`**: runs the same, unmodified `/app/tck-runtime.jar` on the host JDK
  (17 or later, `JAVA`, default `java`), with `DspTck.java` compiled in memory by
  the JDK source launcher, so no `javac` is needed. Set `TCK_RUNTIME_JAR` to an
  already extracted jar; otherwise `run.sh` fetches it without Docker from
  `registry-1.docker.io` (anonymous token from `auth.docker.io`, 30 s connect
  and 600 s transfer limits): the image manifest, checked against the pinned
  digest (`TCK_IMAGE` must be `repository@sha256:<digest>`, without a tag),
  then its layers from last to first, each checked against its manifest digest,
  until one holds `app/tck-runtime.jar` (about 19 MB), which must be a regular
  file. Either way the jar must match `TCK_RUNTIME_SHA256`, the SHA-256 of the
  pinned image's jar; any other jar is refused before the JVM starts. Change
  `TCK_IMAGE` and `TCK_RUNTIME_SHA256` together. This exercises the actual
  Eclipse tests and HTTPS callbacks, but not the image's JVM.

For example, `make validate TCK_RUNNER=local`. Both runners use the same fixture,
selection and report check.
