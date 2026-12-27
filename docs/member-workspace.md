# My workspace: people, pairing and sharing

This control-plane release separates human member profiles from machine
credentials while preserving legacy access and existing leases. A browser
session, a paired machine credential, a registered runner, and permission
to execute or share work are different things.

## 1. People and project access

Open **My workspace**. Existing legacy human tokens can explicitly adopt
a personal member profile without gaining new privileges. A legacy token
already registered as a runner cannot be adopted as a person. Keep legacy
machines on their existing credentials or invite a separate human member.

Administrators and mapped project owners can invite a new project member.
Viewers have read-only project access. Contributors/agents can create tasks,
own and pair machines, and work within existing task/route constraints.
Project owners supervise routing and review within their project; only
administrators grant the owner role or manage global scope. A scoped token
does not gain access to another project even if the same member later gets
another membership.

The invitation returns a human sign-in token once. Send it privately to the
person; never place it in a repository or public link. An administrator can
grant an existing member ID another project role, creating a separate scoped
human credential. Member directory and credential metadata remain visible
only as allowed by project scope and role. Role changes/removal revoke
affected scoped credentials and paired descendants; they do not remotely
stop existing local code or model processes.

## 2. Pair a machine securely

A signed-in human contributor, owner or administrator opens My workspace,
selects **Pair a machine**, chooses a friendly label, CLI or T3 connection
type, and a short lifetime (1, 5 or 15 minutes). A viewer cannot pair a
machine. The secret code is revealed once; a pending code can be cancelled.
It cannot be recovered from the pairing history or a URL.

On the intended machine, use the matching complete Workboard source/runtime,
not just a copied standalone CLI. Choose a new token file in an existing
private directory outside source control. Substitute the actual trusted
board URL and local path:

```text
python boardctl.py --url "https://work.example/board" pairing redeem --save-token "/private/path/to/machine-token"
```

Paste the code into the hidden terminal prompt. The CLI also supports
--code-stdin from an explicit secure input source; do not put the code in
shell arguments, environment variables, prompts, public logs or URLs.
The redeemed child token is not printed. The file is bound to the board
and protected by current-user Windows DPAPI or private Unix file permissions
(0600 inside a user-owned 0700 directory). It cannot be used as a browser
sign-in credential.

After redemption, the human's workspace shows the child machine credential
metadata. It is not yet a registered runner, and no model was started. If
redemption outcome is uncertain, inspect the pairing history and revoke its
issued child if necessary before creating another code. Do not blindly retry
a lost one-time response. A child token is individually revocable without
ending the human browser session. Revoking a parent human credential may
also revoke its paired children.

## 3. Register, approve and opt in locally

The same machine-token file is used privately on the intended machine.
A direct CLI worker can register without T3:

```text
python boardctl.py --url "https://work.example/board" --token-file "/private/path/to/machine-token" runner register --state "/private/path/to/runner.json"
```

Its paired label, project and connection kind are inferred from the file.
For T3, first inspect the reviewed [workflow template](t3-code.md) and
configure your own native executable/profile, approved workflow, worktree
and provider authorization locally. Registration includes the exact matching
reviewed configuration:

```text
python boardctl.py --url "https://work.example/board" --token-file "/private/path/to/machine-token" runner register --state "/private/path/to/runner.json" --t3 "/absolute/path/to/t3" --base-dir "/absolute/path/to/t3-data" --workflow "agent-workboard" --configured
```

The owner/administrator reviews the pending registration in Settings >
Connections and approves it. The machine operator enables participation and
runs the bounded readiness heartbeat as documented in [Runner routing](runner-routing.md).
Use the same global --token-file and --runner-state for all routed claims
and exact-lease operations. New T3 starts additionally use explicit
--authorize-start and a separate per-dispatch state file.

No step here starts a model merely to show readiness. The server sees
registered identity, scoped member ownership, heartbeat receipt time,
reported readiness and actual board claims, not secret paths or an attestation
of provider quota. Pause admission and local disable prevent new work;
existing exact-lease work can finish, and explicit local stop remains separate.

## 4. Share a personally owned worker (optional)

A paired runner starts private to its owning member. Other project members
cannot silently spend its provider quota or use its machine identity.
In My workspace > My machines > Sharing settings, only the owning human
sets one of:

- Private: only the owner's requested work.
- Entire project: eligible requests from project members after local consent.
  Explicitly opt into legacy unattributed tasks only if intended.
- Selected members: only requests from specific member identities after
  local consent.

The task requester is a member identity, not a display name. Only the owning
human or its exact child sees the full selected-member allowlist; other
project observers see the safe mode, count and their own sharing eligibility. Old tasks may
be unattributed; the authorized owner can explicitly adopt requester
ownership on eligible Ready/Blocked tasks. A project routing policy or pinned
target never overrides personal sharing, owner approval, local consent or
task constraints. Policy changes reset the sharing generation.

On the intended machine, inspect the current policy with runner status and
acknowledge its exact generation:

```text
python boardctl.py --url "https://work.example/board" --token-file "/private/path/to/machine-token" runner sharing-consent --state "/private/path/to/runner.json" --generation 1 --allow
```

The command displays the exact policy and requires an interactive terminal
confirmation (type ALLOW). Replace 1 with the live generation; this is not
a fixed or reusable consent. To withdraw local sharing consent, use --deny
with the actual generation. Neither command starts an agent. The browser
shows pending or confirmed local consent but cannot acknowledge on the
machine's behalf. Existing exact-lease work is not remotely cancelled by
sharing changes.

## 5. Integrations: setup, not fake connection

- **T3 Code:** optional local workflow adapter, requires configured T3
  Workflows and provider authorization. See [T3 Code](t3-code.md).
- **Generic CLI:** compatible with authorized coding agents and scripts,
  including local skills and deterministic hooks. No T3 required.
- **Codex / Claude Code:** use the worker CLI/skill or a compatible local
  MCP client. The bundled stdio adapter can be run on the trusted local
  host with an explicitly provisioned scoped environment credential:

  ```text
  python -I -B /absolute/path/to/workboard/board/mcp.py --url "https://work.example/board" --token-file "/private/path/to/machine-token"
  ```

  It is read-only by default. Local write mode requires explicit
  --allow-write, per-call confirmation and exact lease fencing when
  applicable. It supports the protected paired token file (or BOARD_TOKEN_FILE)
  bound to the same URL/project. Alternatively configure a dedicated scoped
  BOARD_TOKEN, BOARD_PROJECT and BOARD_URL privately, but never both token
  sources or a global admin token. Do not extract a raw paired bearer. See [Codex MCP](https://developers.openai.com/codex/mcp/),
  [Claude MCP](https://code.claude.com/docs/en/mcp), and
  [T3 tools](https://t3.codes/docs/tools) for host setup.
- **ChatGPT / Dot:** custom connection availability depends on the app,
  account and workspace. The local adapter is not a deployed remote OAuth endpoint. The separately
  available [hosted OAuth MCP](integrations/mcp-hosted.md) is disabled by
  default and requires reviewed operator deployment and member consent.
  Neither adapter installs a plugin or can wake a Dot.
  Use only a supported authorized connector. See
  [OpenAI MCP documentation](https://developers.openai.com/learn/docs-mcp).
- **Custom:** use the scoped API and protocol with trusted code on the
  worker host. No arbitrary server-side shell is exposed.

The integration catalog reports actual registered personal connections where
known. It does not infer a provider's sign-in or start a model from a
browser click. Advanced workflow/supervisor/budget/knowledge capabilities
remain separately tracked in the [product roadmap](roadmap.md); only
tested implemented entry points are presented as available.

## 6. Revoke and recover

From My credentials, revoke only the intended child if a machine is lost or
no longer authorized. Parent revocation or project role change can revoke
multiple child credentials. Stop/reconcile active local work first when
possible; revocation blocks API access, but is not a remote kill command.
The old lease and review gates remain authoritative until explicitly
reconciled. Keep human access separate from machine token files and don't
recover a credential by reading someone else's private machine state.
