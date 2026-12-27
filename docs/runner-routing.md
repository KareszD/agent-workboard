# Runner routing and connections

Workboard coordinates scoped claims, not remote execution. Each person can
continue to use ordinary board agents, register their own CLI worker, or
register a locally configured T3 Code runner. T3 is optional.

## Where to see it

Open the desired project, then **Settings**. The project routing section
shows the current policy and ready/pending runner counts. Connections lists
the runner's label, kind, member credential name, opaque connection ID,
approval status, recent heartbeat and reported readiness. A claimed task is
shown separately from a runner's readiness.

A runner's reported readiness is not proof of safe provider permissions or
execution. The website does not probe your PC, install T3, sign into a
provider, send arbitrary commands, or launch a worker. Heartbeats are
time-limited observations; the board treats them as stale after its displayed
heartbeat window (90 seconds). A recent heartbeat can belong to a pending,
disabled or locally unready connection. Browser sign-in is independent.

## Project routing policy

Only an owner or administrator of the selected project can change its policy.
The default is Manual/direct. Upgrading does not enroll, approve or enable
any worker automatically.

| Setting | Eligible claims |
| --- | --- |
| Manual / direct | Ordinary unregistered direct claims, with existing scoped access. |
| Manual + approved runners | Direct claims plus eligible approved registered workers. |
| Approved runners only | Only approved, recently online and ready registered CLI or T3 workers. |
| Selected runner only | Exactly one approved runner; no fallback if it is offline, disabled, revoked or not ready. |

A selected runner is an explicit registered identity, not a person's display
name, model, browser session, or computer discovered from the network. A
pinned approved runner can be offline; the task waits. Any/mixed routing
allows eligible runners to claim according to the existing atomic queue,
dependency and file-lock constraints. It does not send a remote launch
instruction or guarantee a particular worker wins an eligible claim race.

Owners can override the project default when creating a task or in the task
inspector while it is Ready or Blocked. Choosing Project default clears the
override. A registered-only task may be globally available to a matching
runner but unavailable to a direct/manual caller; the task view separates
these restrictions. Policy edits govern future claims only. An existing
active lease retains the claimed runner identity and all existing fences.

## Register a worker machine

Use the matching full Workboard release (the local registration adapter
requires the board module next to boardctl.py). Invite each PC as a separate
project Agent credential in Members & setup. A Viewer cannot register, and
an administrator token is not a worker token. One credential can register
one runner; use a distinct token per PC rather than copying the same one
across a team. Keep token, runner state and lease receipts private.

Set BOARD_URL, BOARD_PROJECT and BOARD_TOKEN as shown in the main README.
Choose an existing private local directory outside all Git checkouts (owner
only permissions; chmod 700 on Unix). Use a new absolute runner state path
for this machine. Do not put its state or secrets in a repo, prompt, browser
storage or shared logs. The state records opaque registration identity and
local configuration fingerprints, not provider credentials.

### Non-T3 CLI worker

Install nothing else if you already have a compatible local agent or Python
script. Register without opting in to work:

```text
python boardctl.py runner register --state "/private/path/to/runner.json" --label "My CLI worker" --kind cli
```

The registration is pending. The project owner/admin sees that name in
Settings > Connections and approves it after confirming the member and
machine identity. The operator then enables participation locally:

```text
python boardctl.py runner enable --state "/private/path/to/runner.json"
```

While available, keep sending bounded, model-free heartbeat observations.
The watch can run separately from actual agent work, and must be monitored
if the process exits.

```text
python boardctl.py runner watch --state "/private/path/to/runner.json" --interval 20 --max-seconds 1800
```

Only once the connection is approved, locally enabled and ready may that
registered worker claim a routed task:

```text
python boardctl.py --runner-state "/private/path/to/runner.json" wait-claim --wait-seconds 120
```

Use the **same global runner-state flag before the subcommand** on every
claim, renewal and fenced checkpoint, release and submit. For example, with
BOARD_LEASE privately set from that actual claim:

```text
python boardctl.py --runner-state "/private/path/to/runner.json" hook before-edit T-1
```

Do not replace an expired or uncertain receipt, bypass routing or omit the
runner identity by switching tokens. Stop editing and reconcile.

### Optional T3 Code runner

First configure the trusted local T3 installation and workflow according to
[the T3 integration guide](t3-code.md). Replace the illustrative paths with
actual absolute paths on that worker. The operator must explicitly attest
reviewed workflow configuration with --configured; a readiness heartbeat is
not proof a provider is signed in or authorized to spend quota.

Register without starting any workflow:

```text
python boardctl.py runner register --state "/private/path/to/runner.json" --label "My T3 worker" --kind t3 --t3 "/absolute/path/to/t3" --base-dir "/absolute/path/to/t3-data" --workflow "agent-workboard" --configured
```

After the owner approves, opt in locally and send bounded heartbeats using
the same reviewed configuration:

```text
python boardctl.py runner enable --state "/private/path/to/runner.json" --t3 "/absolute/path/to/t3" --base-dir "/absolute/path/to/t3-data" --workflow "agent-workboard" --configured
python boardctl.py runner watch --state "/private/path/to/runner.json" --t3 "/absolute/path/to/t3" --base-dir "/absolute/path/to/t3-data" --workflow "agent-workboard" --configured --interval 20 --max-seconds 1800
```

There are no model/provider calls in the registration or readiness probe
itself. To dispatch a real task, review the plan with the registered identity
and explicitly authorize one local T3 workflow start. Use separate private
runner and dispatch state files:

```text
python boardctl.py --runner-state "/private/path/to/runner.json" t3 plan --t3 "/absolute/path/to/t3" --base-dir "/absolute/path/to/t3-data" --workflow "agent-workboard"
python boardctl.py --runner-state "/private/path/to/runner.json" t3 run --t3 "/absolute/path/to/t3" --base-dir "/absolute/path/to/t3-data" --workflow "agent-workboard" --state "/private/path/to/dispatch.json" --authorize-start
```

Run/resume require the same runner identity and matching reviewed local
configuration. Never start a second workflow because a receipt is missing.
T3 starts may consume the provider's quota or incur its usage charges.

## Status, disable and recovery

Inspect the existing local registration:

```text
python boardctl.py runner status --state "/private/path/to/runner.json"
```

To stop future local participation, disable the runner locally:

```text
python boardctl.py runner disable --state "/private/path/to/runner.json"
```

Local disable persists before sending the readiness withdrawal; owner
approval is a separate setting. An administrator/owner can independently
pause new work in the board's Connections section (Resume admission re-enables it). Neither action stops any agent's execution or releases a task. Existing
exact-lease work can finish normally, including renewal and handoff. If
you intend to interrupt it, stop and reconcile active work with its existing
valid lease; for T3 use its safe stop/reconcile commands before release.
Credential revocation immediately ends board access, but does not stop a
running local agent. Do not reassign the scope until the previous worker is
confirmed stopped, even if its lease has expired.

Keep the same runner state for the lifetime of that registration. Do not
copy its state to another PC or silently change its T3 profile/workflow
mapping. If configuration changes, use a distinct approved registration and
retire the previous one safely with the owner. A lost state is not permission
to create another runner with the same credential.

Pending registration, owner disabled, locally disabled, offline, T3 not
installed, server unreachable, workflow configuration unavailable, and
revoked credential are separate concepts. Only a recent ready report and
owner enablement make a registration eligible. All existing task locks,
lease fences, maintenance controls and human review still apply.
