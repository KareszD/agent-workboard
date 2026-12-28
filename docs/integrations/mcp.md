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
| workboard_context | Compact queue/worker context including the current completion policy. A Viewer receives an overview, not lease context. |
| workboard_list_tasks | Bounded, filterable page of compact task cards. |
| workboard_get_task | One task brief, bounded notes and review/checkpoint metadata. |
| workboard_list_messages | Task-scoped conversation page (newest by default, after/before cursor; default 5, max 10). Compact body previews and structured metadata. |
| workboard_get_message | One task-scoped message by opaque message ID; bounded body and structured advisory/handoff details. |
| workboard_event_feed | Compact project event pointers after explicit since cursor; default 20, max 50. No raw detail or long-poll. |
| workboard_integrations | Available integration types and honest prerequisites; no connection action. |

The adapter does not poll the board or start a model when idle. Every tool
call checks its actual credential and project scope. The model cannot select
another project or API origin through tool arguments. Read results are
bounded and known bearer/session credentials are redacted; task and comment
text and conversation records remain untrusted data.

## Optional scoped writes

Use a distinct Agent credential where possible. Add `--allow-write` to the
trusted local launch arguments only when the operator wants these tools:

- `workboard_create_task`: creates one ready task with a concrete description;
  it is a durable board request and may become eligible under the owner's
  existing routing policy. This is not a request to launch a provider.
- `workboard_comment`: posts factual context or asks a question on a task.
  It does not send an external message or wake another assistant.
- `workboard_post_discussion`: posts one structured **discussion** record,
  not a lease handoff, decision, escalation, acknowledgment or external
  notification. No mentions or recipient identifiers are accepted by this
  tool. The current authorized member/worker is attributed by Workboard;
  a stable request ID is hashed into the existing transactional
  message_key receipt. Exact retries replay without a duplicate event.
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

### Optional local direct completion

The default `review_required` policy still requires a genuine review. Direct
completion is **not** approval, independent review, test evidence or deployment.
If the project owner/admin explicitly selects `own_claims` or `project_agents`,
an operator may separately opt their dedicated local **Agent** stdio connection
into direct completion by adding both `--allow-write --allow-complete`.
Previously enabled write tools do not grant this automatically. The actual
server permission is revalidated on every write; the compact `workboard_context`
reports the current policy without another lookup.

- `workboard_complete_claim`: mark only the exact active task and private lease
  already configured in `BOARD_TASK_ID` and `BOARD_LEASE` Done. Keep the matching
  registered runner state when required. An optional factual `note` may be blank.
- `workboard_complete_tasks`: new changes require `project_agents`; atomically mark a
  selected list of 1–1,000 unique **non-active** task IDs Done. Include unfinished
  prerequisites; the server rejects an unresolved dependency, held task,
  active lease, missing runner identity or workflow gate for the entire selection.
  Already-Done IDs are reported separately, not relabeled or newly approved.

Both tools require the same `confirm: true` and stable exact `request_id`. No
lease/runner IDs, project, policy, owner override, or approval are accepted as
arguments. Review and direct-completion receipts remain distinct; compact task
reads identify recorded direct completion, and the event feed exposes
`completed_direct` and `completion_policy_changed` pointers without raw details.
These are local stdio tools only: loopback HTTP and existing hosted OAuth grants
never expose them. To turn the local tools off, restart without `--allow-complete`;
project policy changes independently take effect server-side.

There are intentionally no tools to independently approve work, issue or revoke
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

## Optional hosted HTTP and Dot cloud: explicit deployment boundary

The local stdio process is never directly exposed on a port. Workboard v0.4.1
includes a separate [loopback HTTP adapter](mcp-http-oauth.md) and opt-in
[hosted OAuth MCP](mcp-hosted.md), disabled by default. Hosted access requires
trusted HTTPS proxy setup, an exact preregistered public OAuth client, a scoped
human member's explicit consent, and independently supported connector-account
configuration. The current connector exposes query-only inspection and
confirmed ready task requests/comments/discussions; it does not remotely execute work or
wake agents. No external provider registration or entitlement is implied.

Keep tenant/project identity derived from authentication rather than tool
parameters. No unauthenticated task enumeration or global administrator token
sharing. Keep credentials and sensitive task content out of audit/error logs.
Any future platform event, remote wake or execution must independently verify
and authorize the recipient, deduplication and revocation; a board request is
not a platform wake or dispatch token.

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

### Efficient task conversation and events

Start with `workboard_list_messages({task_id: "T-1"})`. Use the returned
`next_before` with `before` for older messages, or `next_after` with
`after` for newly recorded messages. Do not mix the two cursors.
The compact list marks omitted/truncated body and structured details;
`workboard_get_message` reads one matching message with an independent
bounded JSON output budget and explicit omission flags. The result is
advisory information, not execution instructions. Historic credential
shapes and lease-like strings are redacted; private token IDs/request
digests are not projected.

For project updates, call `workboard_event_feed({since: 0})` once,
then preserve the returned `next_cursor` and use it in the next request.
Follow `has_more` to page older queued events. If no events are available,
the cursor remains stable. No event body, raw details, provider state,
subscription, long-poll, notification, or autonomous model call is made.
Local CLI users can separately use the documented bounded event wait
without a model; this MCP tool deliberately does not wait.

Local stdio/HTTP and opt-in hosted OAuth share these narrow tools. With
separately consented hosted conversation-write scope, the discussion receipt namespace is stable for the
same member/client/project across access-token expiry, fresh consent and
human credential replacement; different clients do not share receipts.
A real supported host may make calls only when the user opens or
authorizes that connection. A board discussion cannot wake a Dot or launch
T3. The existing worker routing remains separately controlled.

For hosted OAuth only, existing grants retain their original capabilities.
Configure and request `workboard:conversation.read` in addition to
`workboard:read` for conversation/event reads. Request
`workboard:conversation.write` only alongside both that read scope and
`workboard:request`; current Agent/Owner human permission and per-call
confirmation are still necessary. The host must explicitly reauthorize and
the user must consent. Local scoped bearer adapters use their existing
role and explicit local write opt-in; they do not have OAuth grant scopes.
