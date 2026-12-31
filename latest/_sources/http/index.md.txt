# HTTP application helpers

```{toctree}
:maxdepth: 1

json_get
openapi
sessions
static_files
untrusted_input
webhooks
```

The `httk.serve.http` package provides small mountable HTTP applications that
do not require a website source tree. Website rendering and publishing remain
under `httk.serve.web`. Every one of these applications bounds request
bodies and never echoes request values; see {doc}`untrusted_input`.
