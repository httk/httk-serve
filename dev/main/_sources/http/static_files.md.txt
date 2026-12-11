# Explicit file maps

Use `create_file_map_app` when an application needs to expose a few known files
without a website source tree:

```python
from pathlib import Path
from httk.serve.http import create_file_map_app

app = create_file_map_app({
    "/dataset.csv": Path("dataset.csv"),
    "/metadata.json": Path("metadata.json"),
})
```

Only the exact declared URL paths are routed. Each must be a canonical,
decoded root-relative file path: no empty, `.` or `..` segment, no trailing
slash, and none of `?`, `#`, `%`, `\`, `{`, `}` or control characters, so
traversal declarations, encoded-looking paths and Starlette route parameters
(which would route a family of URLs) are rejected with a `ValueError`. Starlette `FileResponse`
provides GET/HEAD, ranges, ETag, modification time, content length, conditional
responses, and normal MIME inference. A new response is built for each request:
replaced files and current metadata are visible immediately, while missing
files and paths that are not regular files return 404. The file is opened
before the response starts, so one that exists but cannot be read answers a
fixed plain-text `500` instead of a broken response. Other paths, including trailing-slash variants (which are not
redirected) and paths holding a control character, answer a fixed plain-text
`404`; see {doc}`untrusted_input`.

The helper has no DSP metadata or access-control behavior. Mount it alongside
a DSP application when the publication declarations and file paths have been
aligned by the host application.
