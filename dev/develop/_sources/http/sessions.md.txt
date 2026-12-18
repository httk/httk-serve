# Anonymous sessions

`httk.serve.http.sessions` issues and checks anonymous-session bearer tokens
for clients that have no prior relationship with the server. A client obtains
a token with `POST` at the session endpoint and presents it as
`Authorization: Bearer <token>`. Holding the token is being that session: it
proves continuity of one anonymous party and nothing else, not any external
identity.

```python
from datetime import timedelta

from httk.serve.http import AnonymousSessions, create_anonymous_session_app

sessions = AnonymousSessions(lifetime=timedelta(hours=24))
session_app = create_anonymous_session_app(sessions)

token = sessions.issue()
identity = sessions.authenticate(f"Bearer {token}")
assert identity is not None
print(identity.party.startswith("urn:uuid:"), identity.expires_at > sessions.clock())
```

The tokens are stateless. Each carries a random session identifier and an
expiry time, authenticated with HMAC-SHA256 under a server key, and nothing is
stored: there is no session table, revocation or renewal. A token stays valid
until it expires. The default key is drawn at random for each
`AnonymousSessions`, so tokens do not survive a restart. Pass `key=` (at least
32 bytes) to share tokens between processes, and `clock=` to supply the
current time.

`create_anonymous_session_app` answers `POST` at whatever path it receives
with `{"access_token", "token_type": "Bearer", "expires_in"}`. The field names
are those of an OAuth 2.0 token response, but this is not an OAuth 2.0 token
endpoint. Other methods answer `405`, and every response carries
`Cache-Control: no-store`. Place it at exactly one path.

`AnonymousSessions.challenge` builds the RFC 6750 answer to a request that
authenticates no session:

| Request | Status | `WWW-Authenticate` |
|---|---|---|
| No `Authorization`, or another scheme | `401` | `Bearer realm="…"` |
| More than one `Authorization` field, or `Bearer` without a token | `400` | `error="invalid_request"` |
| An expired token | `401` | `error="invalid_token"`, naming the expiry |
| Any other bearer value | `401` | `error="invalid_token"` |

The realm is the protocol identifier
`https://schemas.httk.org/protocols/anonymous-session`, version `1`, which
`AnonymousSessions.auth` returns as an `auth` object for discovery documents.
The module knows nothing about the protocols it authenticates for: a consumer
uses it only through `auth`, `authenticate` and `challenge`.
