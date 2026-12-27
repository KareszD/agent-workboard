# Connect Workboard to an MCP client

Choose the connection you need. Workboard coordinates jobs; it does not
sign you into a model provider, purchase quota or wake a Dot.

| Connection | What it provides | Setup needed |
|---|---|---|
| Local stdio MCP | Project-scoped task tools in a supported local host | Matching Workboard runtime and scoped token in the host's private configuration |
| Local HTTP MCP | Same scoped tools for a local HTTP MCP client | Start the loopback adapter; each request needs its own scoped bearer |
| Hosted OAuth MCP | Project-scoped task tools in a supported remote custom MCP client | Reviewed server/TLS configuration, pre-registered public OAuth client, member consent |
| T3 Code | An explicitly registered worker executing an approved local workflow | Personal machine pairing, owner approval, local T3/provider authorization |

## Remote connector: owner quick start

**The feature is off by default. Upgrading does not publish an endpoint.**
A label in My workspace → Integrations is a supported setup method, not
evidence that a provider or ChatGPT account is connected.

1. In your chosen host, confirm custom remote MCP is available for your
   account/workspace and supports a preregistered public OAuth client with
   S256 PKCE. Obtain its exact assigned client ID and redirect URI in its
   management UI. Do not invent a callback or enter a Workboard access
   token into a remote connector. If unsupported, use local MCP instead.
2. On the board host, keep the stock service loopback-only and configure a
   reviewed HTTPS reverse proxy. Start with read-only scope. Copy values
   individually from [the example](mcp-hosted.env.example) into the
   existing reviewed service configuration; do not overwrite existing
   secrets or replace the entire service environment. The example is
   disabled and contains no credentials.
3. For an existing managed installation, check whether its immutable
   supervisor permits these new variables. Older controllers intentionally
   strip unknown configuration. If needed, arrange a reviewed manual
   supervisor/service reconfiguration and restart before enabling it.
   A Settings toggle or browser refresh cannot change that process.
4. Verify the actual installed runtime health reports exactly the expected
   OAuth MCP resource and project. Check the two standards-based discovery
   metadata URLs (see [administrator setup](mcp-hosted.md)) via the TLS
   proxy. Confirm unauthenticated MCP gives 401 with the metadata challenge,
   no credentials are accepted in URLs and no other application is routed.
   Do not expose the stock port or the separate loopback HTTP adapter.
5. Register the exact resource URL in the host's supported custom connector.
   When redirected to Workboard, sign in directly to the board using your
   project-scoped **human** member account. Review the client name, project,
   resource and scopes. Choose Allow only for the intended connection;
   a global administrator, legacy bearer or machine token cannot consent.
6. Ask the connected host to read project status and a disposable test card.
   Revoke the grant on the board's /api/v1/oauth/connections page
   (include the configured prefix if present), and confirm the host's next
   request fails. For daily use, create a fresh scoped grant. Add
   workboard:request only when needed and grant it explicitly; task
   creation/comment/discussion tools still require explicit user confirmation.

### What the hosted connector can and cannot do

- Read project status and task cards; optionally create ready task requests
  and comments. To read conversation records and compact event pointers,
  separately configure and consent to `workboard:conversation.read`. To
  post inert discussions, explicitly consent to `workboard:conversation.write`
  along with conversation-read and request scopes. Existing grants never
  gain these capabilities automatically. Request attribution is the member; it does not claim or
  launch an execution, approve review, control a runner, or access files.
- The short-lived OAuth access token is separate from the Workboard
  credential and expires in 15 minutes. This first profile has no
  refresh tokens: reconnect when required. Reauthorization with the same
  human member/client/project retains exact request replay, even after
  a credential replacement; permissions and consent are checked again.
- Revoking the grant or underlying member credential immediately denies
  future calls. No remote wake or background execution route is implemented.
- Actual ChatGPT/Dot account eligibility, registration, and public TLS
  deployment must be verified for the owner's host. We test the protocol
  against synthetic real HTTP and loopback fixtures, not a live account.
- If the host requires dynamic registration, confidential client auth,
  client metadata documents, refresh tokens, or a specific enterprise
  authentication flow, the narrow current hosted profile may not work.

Official host references:
[ChatGPT custom MCP connection](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)
and [OpenAI OAuth requirements](https://developers.openai.com/plugins/build/auth).

## Local alternatives

Use the matching release and the protected token file from My workspace
machine pairing, or your separate scoped local token. The stdio
configuration is documented in [local MCP](mcp.md). For HTTP-only local
clients, see [loopback HTTP](mcp-http-oauth.md). Never use a global admin
token, never place a credential in a shared prompt or repository, and do
not reverse proxy the loopback adapter. T3 remains a separately approved
local workflow; it does not depend on remote OAuth.
