# Tests

```
tests/
  conftest.py, *_fixtures.py, *_support.py, browser_fixtures/, clickhouse/, *.mjs
                 shared support (TESTS_DIR, REPO_ROOT) and the JavaScript/browser tests
  module/        tests needing only the httk distributions this repository declares
  integration/   tests needing further httk-* distributions (httk serve with httk-workflow workspaces)
```

Tests may depend only on the httk distributions this repository declares, directly or
through its `dev`/`ci` extras; for *httk-serve* that is *httk-serve*, *httk-core*,
*httk-store* and *httk-atomistic*. Tests needing more (*httk-analyse*, *httk-workflow*, ...)
go in `tests/integration/` and import those distributions unconditionally, without
`importorskip`. New integration tests of combined modules go in the module they test.

- `make test`: the module tests, the normal profile; `make ci` (and GitHub CI) runs the same profile after the format, lint and type checks.
- `make test-extended`: the extended profile; run by `make test-all`, not by `make ci`.
- `make test-js`: the Node tests; `make test-browser`: the Playwright tests.
- `make test-integration`: the integration tests; needs the sibling modules installed.
- `make ci-all`: `make ci`, then the integration tests.

`tools/check_test_layout.py` enforces the layout; `make lint` runs it.
