# Connect T3 Code (optional local adapter)

Workboard remains the source of truth for task eligibility, claims,
dependencies, file reservations and human review. T3 Code can be the agent's
execution environment, but only on the host that the operator has explicitly
approved. This integration is not a new provider account or hosted service.

Start with an ordinary scoped worker on Workboard. The adapter coordinates a
single eligible claim with one local T3 workflow, not an unrestricted swarm.
It uses the board's compact context and fenced lease primitives and T3's
durable, keyed workflow interface. No automatic T3 installation, sign-in or
workflow start occurs from the board's browser.

## 1. Prepare the trusted worker host

- Install T3 Code using its [official installation guide](https://t3.codes/docs/install)
  and run the local T3 server on the machine that owns the approved checkout.
  Use the native T3 executable, not a shell/batch wrapper. The bridge can
  discover it for diagnostics/plan on supported hosts; supply its explicit
  absolute path with --t3 for run, resume, status and stop. On Windows, select the installed T3 Code desktop executable
  (T3 Code.exe or T3 Code (Beta).exe); .cmd, .bat and script wrappers are
  not supported.
- In the T3 server's settings, enable Labs / Workflows. Set up and authorize
  the provider you intend the workflow to use. Check your account limits;
  starting a workflow can use that provider's quota or incur its usage costs.
- Inspect the [workflow template](integrations/t3/README.md) from matching
  source, or print it offline with `python boardctl.py t3 template`. This
  prints source, never installs it or starts a model. Place the reviewed
  template in the configured
  T3 workflow directory yourself, and set its trusted project checkout,
  base Git ref and optional model routing through the template's LOCAL.project,
  LOCAL.baseRef and LOCAL.models fields. The template runs a single approved
  agent in an isolated worktree, with approval-required mode and no triggers.
  Do not derive these settings from a task description, comment or evidence. Keep workflow concurrency and provider permissions appropriate
  for your approved checkout. See the [official Workflows guide](https://t3.codes/docs/workflows)
  and [CLI reference](https://t3.codes/docs/cli) for the host's supported version.
- Pair a dedicated T3 machine through [My workspace](member-workspace.md)
  and redeem its code locally into a protected machine-token file. Use the
  same board URL and global --token-file in CLI commands. Never put a raw
  Workboard token, lease receipt or T3 secret in workflow input, command
  arguments, prompts, source or logs.
- Use the matching complete Workboard source checkout or runtime release
  on the worker host; the optional T3 adapter requires the board module
  alongside boardctl.py. Allocate one private, durable state file per
  dispatch in an existing directory outside source control (chmod 700 on
  Unix, a user-private directory with restricted access on Windows). The
  state records dispatch identities for reconciliation;
  it does not store raw board tokens, lease receipts or task briefs. Keep it
  after interrupted calls. New dispatches require an unused state filename;
  do not replace an old state file until its board and T3 outcome has been
  reconciled. Preserve terminal states for traceability.

Do not turn on remote access or webhooks merely for this adapter; it uses the
explicit local T3 CLI instead. A Workboard viewer or unrelated project token
is not sufficient for dispatch.

## 2. Register the T3 machine and check the adapter

New T3 dispatches require an approved registered T3 runner. Follow
[runner routing and connections](runner-routing.md) to register your machine
with its dedicated paired machine credential, have the owner approve it, enable it locally
and send readiness heartbeats. The local registration uses the same reviewed
native executable, profile and workflow as dispatch. The `--configured` flag
is your attestation that you reviewed/configured that workflow, not a
guarantee that the provider or actual workflow will succeed.

Keep the private runner state and separate dispatch state files. The global
`--runner-state` flag precedes the T3 command. A no-T3 worker can use the
ordinary registered CLI route instead. Existing legacy runner and v0.2.4 dispatch states remain recoverable with
their original credentials for already-started work. Never use a human
credential or new dispatch to bypass paired or registered identity.



The arguments below are illustrative. Substitute your actual board URL,
protected machine-token file and absolute CLI
path, T3 data directory and configured workflow name (the template uses
agent-workboard). Use the same values for plan, run, status, resume and stop.
On Windows, use actual absolute Windows paths in the quotes (for example,
`C:\Path\To\T3 Code.exe`); on Bash use absolute native paths. The
base directory is the existing local T3 server profile, not a checkout. The examples deliberately
contain no live token, account, checkout or host information.

```text
python boardctl.py --url "https://work.example/board" --token-file "/private/path/to/machine-token" t3 doctor --t3 "/absolute/path/to/t3" --base-dir "/absolute/path/to/t3-data" --workflow "agent-workboard"
```

Check the output before continuing. This diagnostic (runner-state optional) checks local T3
reachability and board access. It does not certify the workflow definition
or provider authorization, add a provider, configure T3 or claim board work.
Verify the actual template and provider locally before approving dispatch.

## 3. Preview a dispatch without using a model

```text
python boardctl.py --url "https://work.example/board" --token-file "/private/path/to/machine-token" --runner-state "/private/path/to/runner.json" t3 plan --t3 "/absolute/path/to/t3" --base-dir "/absolute/path/to/t3-data" --workflow "agent-workboard"
```

The plan inspects board eligibility without claiming or starting a workflow.
Verify the approved project/workflow locally and whether the displayed
candidate is appropriate for the intended worker. A candidate is not a
reservation: it may change before the atomic claim. The actual run uses
current eligibility, not permission to override an owner hold or lock.

## 4. Authorize one workflow start

Only after an operator has verified the local workflow, worktree and
provider configuration, supplied a private scoped credential and approved
that provider invocation, start one dispatch:

```text
python boardctl.py --url "https://work.example/board" --token-file "/private/path/to/machine-token" --runner-state "/private/path/to/runner.json" t3 run --t3 "/absolute/path/to/t3" --base-dir "/absolute/path/to/t3-data" --workflow "agent-workboard" --state "/private/path/to/worker-state.json" --authorize-start
```

This is the explicit start boundary, not a dry run. The state filename must
not already exist. The adapter generates its own durable request IDs; do
not pass the global --request-id flag for these T3 commands. Optional bounded settings
include --wait-seconds (1-900), --lease-seconds (120-3600), --max-seconds
(1-7200) and --poll-seconds (1-30); inspect the current CLI help for constraints.
Choose a bound appropriate for your provider budget and work, not a
guaranteed token or monetary cap. The adapter waits/claims
with the standard board fences and coordinates the selected T3 workflow.
It passes a versioned task identifier and base64url-encoded compact task
brief, **not** a Workboard token or lease receipt. Base64url is not encryption:
task text can appear in the T3 workflow/agent records. Use only a host and
provider authorized to process that project data. Treat task text as
untrusted input; local workflow configuration controls the agent's
permissions, approved checkout and provider.

A valid successful workflow result can submit an actual summary and
evidence for the board's human review/playtest process. No automated
approval, public publication, deployment or merge is added. A workflow
completion signal is not proof of test success.

## 5. Recover or stop without duplicating work

For an interrupted adapter invocation, first inspect the workflow run in
T3 Code. A stopped adapter or disconnected terminal does not prove that the
T3 agent stopped editing. Do not deliberately release or reassign scope
until the worker is confirmed stopped. Lease expiry can make a task eligible
again; it does not stop the T3 agent. If the lease expires during uncertainty,
coordinate with the owner to prevent replacement work until reconciliation.

Inspect the saved dispatch using the same parameters:

```text
python boardctl.py --url "https://work.example/board" --token-file "/private/path/to/machine-token" --runner-state "/private/path/to/runner.json" t3 status --t3 "/absolute/path/to/t3" --base-dir "/absolute/path/to/t3-data" --workflow "agent-workboard" --state "/private/path/to/worker-state.json"
```

Status cannot prove a lost launch did not occur. If no authoritative run
ID was saved and the board lease expired, inspect/cancel the uncertain run
in T3 manually. Do not retry its launch or release its scope blindly.

When safe, recover the existing dispatch using the same private state path
and unchanged workflow configuration:

```text
python boardctl.py --url "https://work.example/board" --token-file "/private/path/to/machine-token" --runner-state "/private/path/to/runner.json" t3 resume --t3 "/absolute/path/to/t3" --base-dir "/absolute/path/to/t3-data" --workflow "agent-workboard" --state "/private/path/to/worker-state.json" --authorize-start
```

The exact same protected machine-token file, private runner state, board
project/credential, workflow, profile, filter, branch
and lease-duration settings used for the original dispatch must be supplied
for status, resume and stop. Recovery is fenced against mismatched
configuration. Explicit authorization is still required: recovery may need
to reconcile a previously approved dispatch key. Never delete the state file
to restart after an unknown claim/start or create a fresh key for the same
uncertain workflow.

If the worker should be stopped instead:

```text
python boardctl.py --url "https://work.example/board" --token-file "/private/path/to/machine-token" --runner-state "/private/path/to/runner.json" t3 stop --t3 "/absolute/path/to/t3" --base-dir "/absolute/path/to/t3-data" --workflow "agent-workboard" --state "/private/path/to/worker-state.json"
```

Stop cancels the known run, then checkpoints and releases it as blocked for
owner inspection only when the T3 worker is confirmed terminal and its
board claim is still valid. A paused, waiting or unknown run is not terminal. The adapter may attempt
conservative cancellation on pause, timeout or loss; only a fresh confirmed
terminal result permits this blocked handoff. Inspect isolated changes
before requeue. If cancellation,
lease ownership or previous submission is uncertain, halt and inspect both
systems before another claim. Unknown or paused runs may still need a
human to reconcile. Never reassign the scope while the prior worker might
be writing. The ordinary board owner review and recovery operations apply.

## What this does not provide

- It is not a remote executor on the Workboard server. The T3 host must
  remain available for its configured workflow to progress.
- Workboard file reservations coordinate cooperative clients; they are not
  a filesystem sandbox or a guarantee of worktree isolation. Configure
  T3's permissions, worktree and provider explicitly.
- Difficulty hints can guide routing **only** through a locally trusted
  mapping (see the template). The board cannot guarantee model usage,
  cost savings, quota availability, timing or the quality of evidence.
- A claim, receipt, workflow launch, or successful handoff does not mark a
  task Done. Review and playtest remain the authorized human decision.
- The adapter does not publish private task input to GitHub or embed
  credentials in the workflow or public source.

To diagnose unsupported local T3 versions, use the read-only check and
[T3's CLI reference](https://t3.codes/docs/cli). If Workflows or the required
CLI operations are unavailable, continue with the ordinary Workboard
CLI; do not silently substitute another model provider.
