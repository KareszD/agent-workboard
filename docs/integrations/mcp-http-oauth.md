# Loopback Streamable HTTP MCP and original OAuth design notes

The opt-in hosted integration is now implemented separately. See [hosted MCP setup](mcp-hosted.md) for the actual source feature and remaining deployment prerequisites. The design notes below describe the initial isolated grant prototype.

## Available here: local HTTP adapter

Run the separately started, optional adapter from a trusted Workboard release:
```sh
python -I -B /absolute/path/to/board/mcp_http.py --url http://127.0.0.1:8080 --project demo --port 8766
```
Configure your HTTP MCP client to use exactly `http://127.0.0.1:8766/mcp`,
with its own project-scoped Workboard bearer in the Authorization header.
The adapter accepts no environment-wide token, no query-string secrets, no
cookies, no administrator token and no request-selected project or upstream
URL. The upstream REST service must be a trusted Workboard endpoint.
An operator may start a separate adapter with `--allow-write`; only then can
a scoped agent/owner create tasks, post comments or inert discussions, for each call with
explicit confirmation and a stable request ID. Task conversation and compact event cursor reads are bounded and non-waiting. The HTTP variant intentionally
offers no claim, exact local lease tools, machine access, or agent launch.

Compatible MCP request modes:
- 2026-07-28: stateless discovery, metadata and matching MCP-Protocol-Version,
  Mcp-Method, and where needed Mcp-Name headers.
- 2025-11-25 and 2025-06-18: initialize, authenticated session, initialized
  notification and protocol/session headers. The session expires after
  30 minutes idle, is bound to the exact bearer digest, and can be deleted.
  A legacy session is not an authentication grant.
- JSON responses to POST; no SSE, subscriptions, server-to-client requests,
  notifications that trigger a write or public webhook. GET returns 405.

Hard local boundary: binds only 127.0.0.1, numeric exact Host including port,
absent Origin or exact same local origin, no supplied forwarding headers,
no CORS response, max 128 KiB body, 8 concurrent connections, 128 legacy
sessions, socket timeout 5s and whole-connection 45s maximum. Modern JSON-RPC
header mismatch 400/-32020; unknown method 404/-32601; unsupported protocol
400/-32022. Upstream credentials are revalidated on each request. Upstream
write fences remain authoritative; retry only the same request ID/body after
an uncertain response. No access logs with URL, headers or body. This local
HTTP server is **not** a hardened internet-facing service; do not reverse
proxy, tunnel, port-forward or expose it. The stdio adapter is unchanged.

## Tested core, not a deployed OAuth connector

`board/oauth_grants.py` is an isolated grant persistence/validation library,
tested without any live host. It implements a preregistered public-client
authorization-code and S256 PKCE exchange, hashed and one-use consent nonces
(5 min), hashed one-use codes (2 min), independently opaque hashed OAuth
access tokens (15 min), grant expiry, exact client/redirect/resource binding,
issuer in callbacks, member/project/current permission callback, explicit
allow/deny, atomic concurrent exchange, and member/client revocation. No
Workboard bearer enters this library. A separate `awo_` token can only be
introspected by the integrating resource server and will not authenticate
the existing board REST or the local MCP HTTP adapter. No refresh token,
OIDC, CIMD fetching, public DCR or confidential-client authentication is
implemented here. This preregistered public-client profile is deliberately
narrow. It is not a production OAuth authorization server.

Supported scopes in the proposed integration:
- `workboard:read`: scoped project status/context/task list/get.
- `workboard:request`: additionally create task/post comment only; requires
  explicit user approval per write and stable idempotency key.
Never grant owner/admin, runner registration, lease, routing, arbitrary
filesystem/shell, model invocation, billing, external messaging, or wake.

## Required hosted integration before connecting ChatGPT

1. Deploy a separately reviewed TLS resource server and authorization
   server with fixed canonical issuer/resource, strictly configured Host
   and Origin, trusted proxy configuration, bounded timeouts/rate limits,
   protected private SQLite storage and logging redaction. Register the
   actual exact production client ID and redirect URI supplied by the
   ChatGPT connector management page. Do not copy a redirect from an
   untrusted request or perform arbitrary CIMD/DCR HTTP fetches. Pre-register
   the public client only if the host supports that mode. A production
   confidential-client mode requires a reviewed authenticated token exchange.
2. Serve RFC 9728 metadata at /.well-known/oauth-protected-resource/mcp
   (for resource https://host/mcp) and RFC 8414 metadata at the issuer
   /.well-known/oauth-authorization-server. Return 401 with Bearer
   resource_metadata URL and minimum workboard:read scope. Deliver
   insufficient_scope on a write when appropriate; request step-up with
   explicit consent rather than widening an existing grant.
3. GET /oauth/authorize validates all input using the preregistered
   client, exact redirect, resource, response_type=code, requested scopes,
   S256 challenge, client state. Require the existing authenticated v0.3
   human member session, never a runner, and server-side verified project
   membership. A user's chosen project is checked by the server, not
   inferred from the client request. Convert the authenticated session
   internally to Principal(member_id, credential_id, project), use a
   server-generated opaque browser-session binding, then GrantStore.begin.
   Render escaped client label/project/scopes as a consent page protected
   with SameSite secure cookie, CSRF, frame-ancestors none and no-store.
   Do not include any board bearer, provider token or internal credentials.
   POST same-origin consent checks current session+CSRF+exact nonce; no
   automatic grant, use GrantStore.consent with the user's decision.
   Return only exact registered callback with code/state/iss or denied
   error/state/iss. Never redirect before validating registered client
   and URI. The HTTP adapter must also supply issuer on valid-client
   authorization error callbacks, per advertised metadata.
4. POST /oauth/token accepts application/x-www-form-urlencoded only,
   TLS only; reject duplicate form parameters, query credentials, unexpected
   keys, overlong values; accept only preregistered public client/no client
   secret in this prototype. GrantStore.exchange enforces PKCE, one use,
   client, resource, redirect and current membership. Return no-store and
   no-cache; never log OAuth codes, state, access tokens, PKCE verifier or
   Authorization. POST /oauth/revoke accepts same registered client and
   exact token, no existence oracle. A CSRF-protected member control UI
   must list and revoke only that member's grants; extend store audit and
   cleanup with v0.3 member/credential revocation and project lifecycle.
5. The hosted MCP handler validates OAuth bearer and resource audience on
   every request. It must translate the introspected grant into a newly
   checked internal board principal, capped at allowed viewer/request
   operations. Implement that inside v0.3 auth/domain/http (not via a
   shared administrator or a stored/reused member board token). Recheck
   membership and grant inside write transaction alongside normal
   authorization and idempotency fence; namespace request IDs by stable
   grant/member/account and record the real member as requester. Explicit
   consent/confirmation for request writes remains mandatory; no workflow
   or provider gets invoked by an MCP request.
6. Verify all real host/account and deployment prerequisites first, then
   test a disposable scoped read-only connection and revocation. Actual
   public custom MCP/plugin administration may need account/workspace
   eligibility; this is not established by the protocol test. Secure MCP
   Tunnel is a possible host-dependent alternative, not a feature of this
   code. Do not equate ChatGPT connector access with Dot wake or background
   execution. No verified Dot-specific event or wake surface is implemented.

Official specifications:
- https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http
- https://modelcontextprotocol.io/specification/2025-11-25/basic/transports
- https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization
- https://developers.openai.com/plugins/build/auth
- https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt
