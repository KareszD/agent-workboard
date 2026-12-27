# Local MCP integration

Agent Workboard includes an optional, dependency-free Model Context Protocol
(MCP) adapter. It gives a local MCP-capable client scoped board tools, not
remote access to a computer or an agent launcher. The board remains the
source of truth for task routing, active leases, and human review.

## Quick start (local, read only)

1. Install a reviewed Workboard release on the machine that runs the MCP
   client. Keep the whole release, rather than copying only boardctl.py.
2. Provision a dedicated project-scoped **Viewer** credential for read-only
   use, or a scoped Agent/Owner credential only when explicitly necessary.
   New member-linked credentials retain their server-side scope. A global
   administrator token is deliberately refused.
3. Supply the board base URL, project ID, and token through the local client
   process's private environment. Do **not** put a real token in a prompt,
   repository, shell history, command-line argument, or shared configuration.

   | Variable | Meaning |
   |---|---|
   | BOARD_URL | HTTPS board base URL (or a trusted local loopback for testing). |
   | BOARD_PROJECT | Exact project ID. |
   | BOARD_TOKEN | Dedicated project-scoped bearer, injected privately. |
   | BOARD_TOKEN_FILE | Alternative protected paired runner-token file, bound to the exact board URL/project. |

   For a paired local machine, use BOARD_TOKEN_FILE (or the adapter's
   --token-file option) rather than decrypting the bearer into a prompt or
   ordinary configuration. Do not set both token sources. The same trusted
   BOARD_URL is required; the project can be inferred from its bound file.

4. Configure the MCP client's local stdio server with your trusted Python
   3.11+ executable, using the absolute path to the release's adapter:

   ```text
   /absolute/path/to/python -I -B /absolute/path/to/workboard/board/mcp.py
   ```

   On Windows, use the actual Python executable and absolute path to
   board\mcp.py. `-I` isolates Python from environment import paths and
   `-B` avoids bytecode files. The process reads newline-delimited JSON-RPC
   on stdin and writes only JSON-RPC on stdout. It does not open a port.
   The same adapter can run as `python -m board.mcp` from the reviewed
   release root.

The read-only tools are:

| Tool | Purpose |
|---|---|
| workboard_status | Project status counts and scoped role. |
| workboard_context | Compact queue/worker context. A Viewer receives an overview, not lease context. |
| workboard_list_tasks | Bounded, filterable page of compact task cards. |
| workboard_get_task | One task brief, bounded notes and review/checkpoint metadata. |
| workboard_integrations | Available integration types and honest prerequisites; no connection action. |

The adapter does not poll the board or start a model when idle. Every tool
call checks its actual credential and project scope. The model cannot select
another project or API origin through tool arguments. Read results are
bounded and known bearer/session credentials are redacted; task and comment
text remain untrusted data.

## Optional scoped writes

Use a distinct Agent credential where possible. Add `--allow-write` to the
trusted local launch arguments only when the operator wants these tools:

- `workboard_create_task`: creates one ready task with a concrete description;
  it is a durable board request and may become eligible under the owner's
  existing routing policy. This is not a request to launch a provider.
- `workboard_comment`: posts factual context or asks a question on a task.
  It does not send an external message or wake another assistant.
- `workboard_checkpoint` and `workboard_submit_review`: available only for
  the exact locally provided active task ID/lease receipt.

Every mutation requires `confirm: true` and a stable, caller-generated
`request_id`. Ask the operator before a consequential write in the MCP host.
The flag is an intent check, not proof of human authorization. Keep the same
request ID and identical arguments to reconcile uncertain outcomes; never
invent a new ID and retry blindly. Existing server permissions and
idempotency fences still apply. Read-only credentials remain read only even
if the write switch is present.

For the fenced checkpoint/review tools, an authorized local worker runner
may additionally provide these private environment variables:

| Variable | Meaning |
|---|---|
| BOARD_TASK_ID | Exact already-claimed task ID. |
| BOARD_LEASE | Current private claim receipt; never pass it as tool input. |
| BOARD_RUNNER_STATE | Optional private local registered-runner state file for a runner-bound lease. |

The runner state can also be selected with `--runner-state`. No runner is
enrolled or approved by MCP. If the lease belongs to a registered runner,
provide that exact runner state; the server rejects an omitted or mismatched
runner. An expired/revoked receipt cannot be revived. Do not start a writing
agent through MCP: use the existing boardctl claim, heartbeat and runner
lifecycle explicitly, then pass the private receipt only to the scoped
adapter. Restart this connection when the authorized task/lease changes.

There are intentionally no tools to approve/mark Done, issue or revoke
credentials, pair or approve runners, change routing, install updates, open
URLs/files, run shell commands, launch providers, contact another person,
or send a Dot wake. The local worker remains responsible for permissions and
honest evidence. Closing or cancelling an MCP request does not undo a REST
mutation already received by Workboard.

## Client examples

These are reviewed setup examples, not automatic installations. Use only a
local environment you control, keep token injection outside source control,
and require host approval for mutating tools.

### Codex CLI / ChatGPT Desktop local support where enabled

Use your private Codex configuration with launcher paths that exist on your
machine. The variable allowlist is preferable to literal secrets:

```toml
[mcp_servers.agent-workboard]
command = "/absolute/path/to/python"
args = ["-I", "-B", "/absolute/workboard/board/mcp.py"]
env_vars = ["BOARD_URL", "BOARD_PROJECT", "BOARD_TOKEN"]
# Paired runner alternative: use BOARD_TOKEN_FILE instead of BOARD_TOKEN.
```

Start the client with those variables supplied by your trusted local secret
store or provisioning process. Optional lease tool variables are separate
and should only be given to the intended worker. See the [official Codex
MCP setup guide](https://learn.chatgpt.com/docs/extend/mcp?surface=cli).

ChatGPT Desktop can support local MCP apps on eligible plugin configurations,
but this repository has not connected one to a particular ChatGPT or Dot
account and does not assume that desktop tools are available on Android,
web, or cloud threads. See [Plugins in ChatGPT](https://help.openai.com/en/articles/20001256-plugins-in-chatgpt).

### Claude Code

With the private environment already supplied, register a local server
(the command below contains no token):

```text
claude mcp add --transport stdio --scope local agent-workboard -- /absolute/path/to/python -I -B /absolute/workboard/board/mcp.py
```

Review the server under Claude Code's MCP controls and keep its write
approvals intact. Refer to the [official Claude Code MCP guide](https://code.claude.com/docs/en/mcp).

### T3 Code

In the chosen local T3 environment's Settings → Tools, add a command MCP
server using the trusted Python executable and the three arguments
`-I`, `-B`, and the absolute adapter path. Configure BOARD_URL and
BOARD_PROJECT for that environment and supply BOARD_TOKEN through the
approved T3 secret handling, not a plaintext settings file. Review the
new session's available tools. See the [T3 Code Tools guide](https://t3.codes/docs/tools).

This differs from `boardctl.py t3`: that optional workflow bridge claims
work and runs an explicitly authorized local T3 workflow on a registered
runner. The MCP connection itself only exposes Workboard tools to the
session; it never creates or launches that session.

### Generic clients

Any compatible local stdio MCP runtime can launch the same command with the
same private scoped environment. The adapter implements the core
request/response tools subset for the legacy 2025-11-25 and 2025-06-18
handshakes, plus the 2026-07-28 per-request lifecycle. No dependency install
or provider API key is required. The actual tests use synthetic JSON-RPC
clients, not a live vendor account; configuration details may differ across
host versions.

Run `python -I -B /absolute/workboard/board/mcp.py --catalog` to see the static
integration availability record. It does not inspect installed providers,
change their configuration, or claim any remote integration is connected.

## Hosted HTTP and Dot cloud: explicit future deployment boundary

This release contains **no** public MCP HTTP listener, OAuth authorization
service, remote wake webhook or ChatGPT plugin installation. A ChatGPT cloud
or Dot connector must use a supported host/account integration. Depending on
the product and workspace policy, OpenAI documents remote HTTPS MCP and a
Secure MCP Tunnel for eligible private servers. Neither account entitlement
nor tunnel provisioning is implied by installing Workboard locally.

A production hosted adapter should be separately deployed and reviewed:

- Use a maintained MCP SDK implementing Streamable HTTP, current protocol
  headers, request size/time limits, Origin/Host validation, TLS, and
  authenticated access. Do not directly expose this stdio process on a port.
- Use OAuth resource-server metadata and approved client authentication as
  required by the host. Map the authenticated member/project/scopes to
  separately provisioned revocable Workboard credentials. Verify audience,
  issuer, expiration, and authorization on every action; never pass a
  provider token through or share a global board admin token.
- Keep tenant/project identity derived from authentication rather than
  from tool parameters. No unauthenticated task/data enumeration. Redact
  credentials and sensitive task content from audit/error logs.
- Require explicit operator consent for any future event delivery or external
  execution. A board request is not a platform wake or dispatch token.
  A verified platform event/connector must independently authorize a
  recipient and provide deduplication/revocation before a remote wake can be
  described as supported.

Official references for that separate work:
[OpenAI custom MCP connectors](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt),
[OpenAI MCP authentication](https://developers.openai.com/plugins/build/auth),
[OpenAI plugin deployment](https://developers.openai.com/plugins/deploy/connect-chatgpt),
and [T3 outside agents](https://t3.codes/docs/outside-agents).

Protocol references:
[Current MCP versioning](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning),
[current stdio binding](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio),
[current tool schema](https://modelcontextprotocol.io/specification/2026-07-28/server/tools),
and [legacy handshake](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle).


Optional HTTP transports are now implemented: [loopback HTTP](mcp-http-oauth.md) and [hosted OAuth setup](mcp-hosted.md). Hosted routes are disabled by default; no actual ChatGPT/Dot registration is implied.
