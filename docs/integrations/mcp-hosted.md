# Hosted OAuth MCP (explicit opt-in)

Workboard now includes the hosted OAuth/MCP server routes, member-session
consent and per-member grant management. They are **disabled by default**.
They have been exercised with a real synthetic HTTP client against a disposable
board; actual ChatGPT/Dot account support, callback registration and a public
TLS deployment are not verified. No integration can wake or launch a Dot.

## Administrator configuration

Only configure this on a reviewed deployment whose backend listens on
127.0.0.1 and is not directly reachable from other machines. Terminate TLS
at the trusted reverse proxy, preserve the exact public Host, and do not
infer authority from user-supplied forwarding headers. Keep the existing
Workboard authenticated UI/session routes under the same public origin.
Use a certificate valid for that origin; disable request URL/header/body
logging for OAuth/MCP at the proxy, cap body at 128 KiB and configure upstream
timeouts/rate limits. Do not expose a plaintext port. No public activation
occurs when merely upgrading Workboard.

Set environment values (illustrative, not actual connector registration):
```text
BOARD_MCP_HOSTED=on
BOARD_MCP_PUBLIC_ORIGIN=https://board.example.invalid
BOARD_BROWSER_ORIGIN=https://board.example.invalid
BOARD_MCP_CLIENTS_JSON=[{"client_id":"registered-client-id","redirect_uri":"https://registered-host.example.invalid/callback","label":"Registered connector","scopes":["workboard:read","workboard:request"]}]
```
The exact pre-registered public client ID/redirect URI comes from the
connector's management page, not from arbitrary incoming authorization
requests. The source supports preregistered public-client S256 PKCE only;
no auto-registration, external client-metadata fetch, client secret, or
confidential-client mode. Some hosts require those features. Confirm the
actual host supports this configuration before connecting. The admin may
omit workboard:request to enforce a read-only connector regardless of user
role. HTTPS is mandatory, exact configured origin and 127.0.0.1 backend
binding are checked at startup. Current member authentication remains
necessary. Legacy or global administrator bearers and machine credentials
cannot grant OAuth access. Use an ordinary project-scoped human member.

Endpoints served on enabled deployment:
- MCP resource: /api/v1/mcp
- resource metadata: /.well-known/oauth-protected-resource/api/v1/mcp
- authorization metadata: /.well-known/oauth-authorization-server
- authorization page: /api/v1/oauth/authorize
- token endpoint: /api/v1/oauth/token (form encoded)
- revocation endpoint: /api/v1/oauth/revoke (form encoded)
- member grant management: /api/v1/oauth/connections

The authorization landing page is inert until a same-origin authenticated
member grants the exact requested scopes. An existing Workboard Strict,
HttpOnly, Secure cookie authenticates the same-origin fetch; otherwise
the member signs into Workboard directly, not the connector. The server
requires current browser identity, exact Origin, custom anti-CSRF header,
short-lived session-bound consent nonce and explicit Allow. Deny returns a
registered callback with state/issuer and access_denied. The board credential
never enters the callback, OAuth code, OAuth token or remote MCP session.

Tool authorization is enforced independently of the visible consent labels.
The original scopes are unchanged: `workboard:read` exposes status,
list/get cards, integration availability and project overview, without
active worker leases; `workboard:request` adds ready task creation and
comments for agent/owner human members.

Two independent opt-in scopes extend hosted collaboration:
- `workboard:conversation.read` adds task conversation pages, a specific
  message and compact project event pointers. It requires `workboard:read`.
- `workboard:conversation.write` adds **only** inert discussion posting.
  It requires both `workboard:request` and `workboard:conversation.read`,
  plus current agent/owner membership.

The registered client must explicitly allow the new scopes and the human
member must approve a new authorization grant. Existing grants never gain
these tools on an upgrade, and ordinary read/request grants keep their
catalog. A direct ungranted tool call returns an insufficient-scope
challenge; the connector must separately obtain consent, never silently
reauthorize.
Write tools require confirm=true and a stable request ID, and still call
the existing scoped domain authorization and replay fence using the actual
human's identity. Request attribution is the member, never a shared
administrator. The host must ask for the user's approval before write
calls; confirm is an intent marker, not a way to bypass host confirmation.
No direct claim, autonomous execution, provider launch, review approval,
routing, machine access, arbitrary API proxy or webhooks.

PKCE is S256, consent nonce 5 min, authorization code 2 min, opaque hashed
access token 15 min and grant max 1 hour, current member/credential and
resource audience revalidated at every request. This narrow first hosted
profile does not issue refresh tokens. Clients must reconnect on access-token
expiry; unattended background use is not promised. Active grants are capped
at 32/member/project and 10,000/server; OAuth actions are bounded to 180/min
globally. The existing managed update gate protects grant/domain operations
and pauses new grant issuance on drain. OAuth tables live in the regular
Workboard database and managed backup; restrict its file permissions just
as for the existing member credentials. Members can revoke their own
project grants from /api/v1/oauth/connections. Revoking the underlying
member or human credential immediately invalidates its access. OAuth
bearers are never accepted as Workboard REST credentials.

The hosted MCP supports modern stateless Streamable HTTP and legacy
initialize with exact bearer-bound, expiring MCP sessions. Each request
authenticates independently; no unauthenticated tool discovery or cookie
fallback. No external SSE, background agent invocation or unsolicited
notification pathway. The separate local HTTP adapter remains loopback-only.

## Local verification and outstanding deployment

Run `python -m unittest discover -s tests -p test_mcp_hosted.py -v`.
The integration tests simulate a trusted reverse proxy using a real loopback
HTTP request with configured HTTPS Host/Origin. They verify the actual
member session, consent, code exchange, hashed separate bearer, MCP
initialize/read/write, request attribution, replay, revoked grant and
credential, exact redirect/client/resource, PKCE failure, concurrent
exchange and CSRF. They do not prove external TLS, actual ChatGPT connector
registration or browser account/plan eligibility. Independently validate
the deployed TLS and reverse-proxy setup, configure the exact registered
production client/redirect only with the owner's explicit approval, and
test a disposable scoped read-only connection and revocation before live
use. No actual Dot connection or wake contract is implemented.

Official references:
- https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http
- https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization
- https://developers.openai.com/plugins/build/auth
- https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt

## Reverse-proxy path prefixes (optional)

For an installation exposing Workboard below a fixed path prefix, set the
trusted server config, not an incoming HTTP header:
```text
BOARD_MCP_PUBLIC_PREFIX=/board-new
BOARD_MCP_BOARD_HOME_PATH=/board/games/demo/
BOARD_MCP_PROJECT=demo
```
The last setting is optional in standalone multi-project deployments and
recommended for a single-project public gateway. A scoped human member
of another project cannot authorize this connector. The origin remains
the HTTPS scheme and authority, with no trailing slash; prefix is a
canonical slash-separated path, with no trailing slash, percent escapes,
dot segments or query. The return-home path is a canonical same-origin
absolute path ending in slash. Neither Host forwarding headers nor
X-Forwarded-Prefix can change the issuer, audience or links.

For example with public origin https://board.example.invalid:
- MCP resource: https://board.example.invalid/board-new/api/v1/mcp
- OAuth issuer: https://board.example.invalid/board-new
- Protected resource metadata:
  https://board.example.invalid/.well-known/oauth-protected-resource/board-new/api/v1/mcp
- Authorization server metadata:
  https://board.example.invalid/.well-known/oauth-authorization-server/board-new
- Token endpoint: https://board.example.invalid/board-new/api/v1/oauth/token
- Member grants: https://board.example.invalid/board-new/api/v1/oauth/connections

This is the RFC 9728 path-qualified resource metadata and RFC 8414
path-qualified issuer metadata layout, not /board-new/.well-known aliases.
The reverse proxy must strip the configured prefix on the canonical
/api/v1/ routes before passing them to the loopback stock server; forward
the two exact root well-known metadata paths unchanged. Translate only
the exact reviewed Workboard session cookie Path=/api/v1/ to the private
canonical prefix (never Domain or a wider root path). No OAuth token
or session cookie may be forwarded to another application, archive
or legacy authentication surface. Forward standard MCP request metadata
and response MCP-Session-Id only on the exact MCP route. The consent
page uses the trusted prefixed API/asset paths and the existing signed-in
member cookie. Standalone root-path configuration remains unchanged.

The old immutable managed supervisor may intentionally strip new
BOARD_MCP_* settings from child processes. In that case the source can
upgrade normally with the hosted feature disabled, but enabling it
requires an independently reviewed, manual supervisor/service
configuration and restart (or a new reviewed controller supporting those
explicit settings). Do not rely on a UI toggle or merely adding variables
to the board's shell environment. Confirm the runtime health advertises
the exact configured hosted resource/project before any public proxy route
is admitted. Do not enable public hosting without explicit owner approval,
reviewed TLS/proxy configuration, exact preregistered client/redirect and
verified supported connector-account setup.

Tests: `python -m unittest discover -s tests -p test_mcp_prefix.py -v`.
RFC references: https://www.rfc-editor.org/rfc/rfc8414 and
https://www.rfc-editor.org/rfc/rfc9728.

An exact retry by the same human member, registered client and project keeps the same idempotency fence even after revocation and replacement of the original human credential and an explicit new OAuth consent. Current credentials and scope are always revalidated before replay. Different registered clients, projects or members retain separate namespaces; a changed payload with the same request ID is rejected. The member/project connector receipt quota cannot be reset by token rotation.

OAuth access tokens (`awo_`), authorization codes (`awc_`) and consent transaction secrets (`awq_`) are opaque protocol credentials, not board task text or request keys. Their digests, not plaintext, are stored in the OAuth grant store. Ordinary board APIs reject credential-shaped values in request content and redact them when reading previously imported data; MCP and local T3 boundaries reject dispatch containing them. These checks complement, rather than replace, keeping credentials private.

Hosted inspections use a query-only project snapshot: expired leases are projected as ready without reaping or recording worker presence. Explicit task requests and comments use request-only transactions, preserving the actual member requester and recording only their intended change; they cannot claim, renew, approve, alter routing, or mutate someone else's lease. Existing ordinary REST behavior is unchanged.

The connection-grant page distinguishes revoked, original credential/client no longer authorized, waiting for code exchange, access token issued, and no current access token. These are server-verified grant/access expiry states, not proof the external connector is running or connected.

Task conversation and compact event MCP reads use the existing query-only
project collaboration snapshots, with current scoped membership checked,
no worker presence or lease reaping. Discussion writes, with the separate consented conversation-write scope, use the existing
atomic message+event receipt, not a second generic replay row. The key
namespace binds the host's registered client, durable human member,
project and caller request ID, surviving reauthorization/credential
replacement while distinguishing separate clients. No hosted handoff,
mentions, approval, decision, workflow start, claim, subscription,
event wait, external notification or wake is exposed. See [MCP tools](mcp.md)
for bounded cursor and projection details.
