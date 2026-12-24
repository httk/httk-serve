# Reading a remote OPTIMADE service

The OPTIMADE client is part of *httk-store*, not *httk-serve*: `OptimadeStore`
(`httk.store.optimade`) is a synchronous, read-only store over another
service's OPTIMADE API, and works with any conforming server, including those
*httk-serve* runs. It discovers the remote entry types eagerly and exposes the
neutral `Store`/`Searcher` query profile of *httk-store*:

```python
from httk.store.optimade import OptimadeStore

with OptimadeStore("https://example.org/optimade") as store:
    for entry_type in store.entry_types:
        print(entry_type.name, entry_type.definition_id)
    structures = store.entry_type("structures")
    search = store.searcher()
    s = search.variable(structures.backend)
    search.add(s.elements.has("Na"))
    for row in search.results(structure=s):
        print(row.structure.chemical_formula_reduced)
```

An unversioned base URL is negotiated through the service's `/versions` list
(major version 1); an explicit `/v1` base is used as given. Pages are followed
through `links.next` lazily, and remote reads never write local state.

See {doc}`httk-store:details/db-optimade-client` for version negotiation,
entry-type binding, response fields, pagination, errors and offline caching,
and {doc}`httk-store:federation` for combining several services or stores with
`FederatedStore`.
