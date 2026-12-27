# Agent Workboard

[![CI](https://github.com/KareszD/agent-workboard/actions/workflows/ci.yml/badge.svg)](https://github.com/KareszD/agent-workboard/actions/workflows/ci.yml) · [Stable releases](https://github.com/KareszD/agent-workboard/releases/latest) · [MIT License](LICENSE)

**A project board built for people supervising autonomous agents.**

[Mission control: follow agents live](docs/mission-control.md) with observed actions, queue and review-time metrics, and transparent reported token/cost coverage. No model calls for status updates.

Small, private by default, self-hostable, and designed so a worker can get useful
work from a compact command instead of scraping a dashboard.

Agent Workboard coordinates tasks and their ownership. Humans decide what needs
doing and review the results. Workers claim eligible tasks, hold expiring leases,
declare touched files, checkpoint interrupted work, and hand back evidence.
The browser is the human control center; the CLI and JSON API are the agent
interface.

**No mandatory subscription · No external Python dependencies · SQLite · MIT**

![Agent Workboard dashboard with synthetic demo tasks](docs/images/board-desktop.png)

> Dashboard shown with fictional sample tasks and workers.

## Why use it?

- **Project Overview:** real recorded contributions, current and expired leases,
  a six-hour delivery chart, owner-recorded consultations and selected progress
  evidence. [Metric definitions and API](docs/overview.md).

- **One work queue for a crew:** priorities, dependencies, explicit touch scopes,
  claims and leases help prevent two agents taking the same task or editing the
  same declared file simultaneously.
- **Pause and recover:** checkpoint and release a task so another worker can
  continue rather than guessing what was done.
- **Human approval:** submit results for review or owner-operated playtesting;
  approve or request rework explicitly. A handoff is not a test result.
- **Agent-first access:** a small stdlib Python CLI and versioned API designed for
  compact, machine-readable answers and actionable errors. Let Python wait for
  eligible work without repeatedly waking a model. Reuse an offline skill and
  local lease hooks instead of repeating agent coordination instructions.
- **Your server, your data:** project-scoped agent tokens and a local SQLite
  database. Use Docker Compose or plain Python, without an AI-provider account.

The board server is not an agent runner, code sandbox or remote shell. It
does not execute worker tasks, invoke models, inspect worker repositories or
confer permissions on a worker's host. An optional local T3 Code adapter can
dispatch a claim to an operator-approved workflow on the worker host. An optional managed supervisor can install
only an explicitly approved official Workboard release.
File-touch locks coordinate declared paths among cooperating clients; they are
not filesystem enforcement.

## Quickstart

### Option A — Docker Compose

Install Docker with a current Compose v2 release. Clone the repository and run:

```sh
git clone --branch v0.5.5 https://github.com/KareszD/agent-workboard.git
cd agent-workboard
docker compose up -d --build --wait
docker compose exec -T board python -m board init --name owner
```

Use the published tag you intend to run (this guide corresponds to v0.5.5).
If your Compose lacks the `--wait` flag, upgrade Compose or check the health
endpoint manually after starting.

The last command initializes the first administrator and prints its token as JSON
**once**. Copy it privately to a password manager or another appropriate secret
store. Do not paste it into a task or commit it to source control. Open
[http://127.0.0.1:8765](http://127.0.0.1:8765) and authenticate with the token.

**Stay signed in:** When you sign into the browser once, leave **Keep me
signed in** selected on your own device. Workboard uses an opaque HttpOnly
browser session cookie, not your API access token in browser storage. A
remembered session lasts up to 90 days since renewal, renews while you
continue using the board, and has a one-year maximum lifetime. Uncheck the
option on shared computers: the browser gets a session-only cookie with a
24-hour server limit. Open **Settings** any time to change the access token,
change the remember preference or sign out/forget this browser. A wrong new
token keeps your current session; a successful change revokes the previous
browser session without revoking its API credential. Revoking the API
credential itself signs out all its browser sessions. An expired or revoked
session requires a new sign-in.

If upgrading from an old browser tab that remembered the token only for that
tab, the app exchanges it for a session-only cookie when possible and removes
the old stored token; you can enable persistent sign-in in Settings. Other
existing users sign in once with their token. CLI/agent bearer credentials and
leases are unchanged.

The repository's CI runs a real Docker startup, first-run initialization and
restart/persistence check; consult its current results for the tagged release.
Native setup is also available if you cannot run Docker.

The service runs as a non-root container user, with a named volume for all
database state. It publishes only to the loopback interface. Later restarts and
normal `docker compose down` preserve the volume; removing volumes deletes
state and should not be an ordinary shutdown.

**Want one-click web updates?** Enroll the managed supervisor when starting:

```sh
BOARD_MANAGED_UPDATES=on docker compose up -d --build --wait
```

On PowerShell, set `$env:BOARD_MANAGED_UPDATES = 'on'` before that command.
After enrollment the default `auto` setting keeps the supervisor on future
recreates. It is not necessary to repeat the opt-in each time. Complete the same
one-time owner initialization only for a new empty database.

If another process owns port 8765, use a different local port:

```sh
BOARD_PUBLIC_PORT=8876 docker compose up -d --build --wait
```

On PowerShell, set `$env:BOARD_PUBLIC_PORT = '8876'` before the Compose command.
Use the same alternate port in your browser and CLI URL.

Compose pins the default browser origin to the exact local address
`http://127.0.0.1:<published-port>` (not `localhost`). This lets the
loopback-published Docker port use browser sessions through its container
network hop. For a real HTTPS reverse proxy, set `BOARD_BROWSER_ORIGIN`
to its exact public origin, e.g. `https://work.example`, before starting
Compose. Do not set a wildcard, path, or untrusted origin.

### Option B — Python, without Docker

Python 3.11 or newer is sufficient; there are no required pip packages.
After cloning the repository, from its root:

```sh
python -m board init --name owner
python -m board serve
```

For one-click web updates on a new native installation, start the supervisor
instead of the plain serve command (do not run both):

```sh
python scripts/supervisor.py
```

The supervisor is your persistent launcher after enrollment. Continue starting
it for this database instead of starting an older base server directly.

Keep the server running in one terminal and open
[http://127.0.0.1:8765](http://127.0.0.1:8765). Stop the native service with Ctrl+C.
Use a separate terminal for CLI commands. State defaults to `data/board.sqlite3`.

To change settings, use `python -m board serve --help` or the supported
`BOARD_HOST`, `BOARD_PORT`, and `BOARD_DB` environment variables.
On the server, keep the same database setting for subsequent local `token`,
`backup` and restore commands.

### Check the service

```sh
curl --fail http://127.0.0.1:8765/health
```

PowerShell: `Invoke-RestMethod http://127.0.0.1:8765/health`.
The health route is intentionally unauthenticated and reports service readiness,
not private task information.

## Work with agents in minutes

The first administrator creates a project and assigns tasks through the
browser or CLI. These examples use a synthetic project; substitute your own
identifiers and descriptions.

### Human operator

On a terminal inside the repository, set the board URL and privately paste the
owner token generated by initialization:

```sh
export BOARD_URL=http://127.0.0.1:8765
read -r -s -p "Owner token: " BOARD_TOKEN; echo; export BOARD_TOKEN
python boardctl.py project-create demo "Demo project"
export BOARD_PROJECT=demo
python boardctl.py add "Write onboarding guide" --description "Add a reproducible local quickstart and verify startup." --priority P1 --model-hint D2 --touches README.md
```

PowerShell equivalent environment setup:

```powershell
$env:BOARD_URL = 'http://127.0.0.1:8765'
$secret = Read-Host 'Owner token' -AsSecureString
$env:BOARD_TOKEN = [System.Net.NetworkCredential]::new('', $secret).Password
Remove-Variable secret
$env:BOARD_PROJECT = 'demo'
```

### Invite team members and pair machines

Open **My workspace** to manage your personal member profile, connections,
credentials and integration setup. Existing legacy human credentials can
explicitly create a profile without changing their role or scope. A legacy
credential already registered as a machine cannot be adopted as a human;
invite a separate person account instead.

Administrators and mapped project owners can **Invite member** from the
board. Choose one project and a human Viewer (read-only), Contributor/agent,
or (administrator only) Project owner role. The personal sign-in token is
shown once. Send it privately to the person; the board does not send anything
automatically. Never copy a human token onto a machine as its runner identity.

A contributor or owner signs in, opens My workspace, creates a short-lived
one-time pairing code for each machine, and redeems it locally into a protected
machine-token file. Registration, owner approval, local participation and
provider authorization are separate steps. T3 is optional; a non-T3 member can
pair a generic CLI machine. Each machine token is independently revocable.

See [My workspace and secure machine pairing](https://github.com/KareszD/agent-workboard/blob/v0.5.5/docs/member-workspace.md)
for exact commands, sharing policy and local consent. Legacy direct credentials
continue to work under their existing roles; they are not silently migrated or
enrolled on upgrade. Advanced legacy token operations remain available to an
administrator.

For a path-prefixed reverse proxy, expose the service at a trailing-slash
URL such as `https://work.example/team-board/`. Strip that prefix when
proxying to Workboard, and rewrite the stock HTML asset paths `/app.js` and
`/styles.css` to `/team-board/app.js` and `/team-board/styles.css`. The app
derives the actual same-origin service base from its script path, so copied
sign-in instructions and `BOARD_URL` use the mounted URL rather than the
domain root. Forward `/team-board/api/v1/*` to the corresponding stock API
path. Do not put credentials in the mount URL. Reverse proxies must also rewrite
the stock browser-session cookie's exact `Path=/api/v1/` to
`Path=/team-board/api/v1/` (including deletion responses). Preserve
`HttpOnly`, `SameSite=Strict`, `Secure`, and `Max-Age`, do not add a
Domain attribute, and do not forward this cookie to unrelated services.
Preserve the public Host and browser Origin; never synthesize an Origin from
untrusted forwarded headers.

### Issue legacy tokens by CLI

For existing legacy integrations or deliberately provisioned advanced credentials, issue separate project-scoped tokens. The authenticated API
works in both plain and managed modes; with the administrator credential and
project environment configured above, use:

```sh
python boardctl.py token-create docs-worker --role agent
```

Alternatively, on the machine running a **plain (unmanaged)** service:

```sh
python -m board token --name docs-worker --role agent --project demo
```

For plain Docker, use:

```sh
docker compose exec -T board python -m board token --name docs-worker --role agent --project demo
```

On an enrolled managed instance, use the API/CLI token operation above; direct
DB token management is reserved for stopped, matching-release recovery.

Give the worker its own token securely. Do not share the administrator token.
The CLI also supports administrator-managed token operations; see
`python boardctl.py --help` and the [agent protocol](docs/agent-protocol.md).

### Agent or worker

An existing worker does **not** need the server or Docker on its machine. It
needs Python and a reachable service URL. Ordinary legacy commands support the standalone
`boardctl.py`; member pairing, registered runner and T3 adapters require the full
matching Workboard release. Use the paired machine token file for new workers. For legacy direct work, configure the process
environment; don't keep the credential in a task or repository file.

```sh
export BOARD_URL=http://127.0.0.1:8765 # replace with assigned reachable HTTPS/VPN address
export BOARD_PROJECT=demo
read -r -s -p "Worker token: " BOARD_TOKEN; echo; export BOARD_TOKEN
python boardctl.py doctor
python boardctl.py skill
python boardctl.py wait-claim --wait-seconds 120
```

Run doctor during initial setup or if the connection changes. Load the
built-in, offline skill once into the agent's trusted instructions (the skill
command prints Markdown; it installs nothing). If your agent host supports
skills, the source checkout also includes
[skills/agent-workboard/SKILL.md](skills/agent-workboard/SKILL.md).

The wait-and-claim command waits in the local Python process, checks eligibility
and atomically claims one task with a compact brief when available. It makes no
model calls, and returns at its deadline or when it must stop. For registered workers, add the same global `--runner-state FILE` before
claim and lease operations. Your own trusted runner can start a model **only when a task was actually claimed**. Do not start
a second worker while its first claim is still active. On an empty queue, the
runner can wait again with bounded backoff or stop. On maintenance, expired
lease, authentication failure or uncertain mutation, stop and reconcile first.

Read the returned task ID, lease ID, scope and acceptance criteria. Use the
actual lease with heartbeat, checkpoint, release or submit. Do not assume the
task ID in an example is yours, or claim work merely because it appears on a
screen. Before returning a result, verify the agreed acceptance criteria and
attach honest evidence. Follow the [agent protocol](docs/agent-protocol.md) for
exact commands, errors and human review.

### Optional automation hooks (no model needed)

Use these deterministic CLI operations with a runner you control. Configure
the worker's private BOARD_LEASE from the claim receipt; replace T-1 with the
actual claimed task ID.

```sh
python boardctl.py hook before-edit T-1
python boardctl.py lease-watch T-1 --lease-seconds 900 --interval 120 --max-seconds 1800
```

The first command verifies and renews the claim with a fresh request; perform no edits on failure.
The second is a **separate, bounded foreground process** while a task is
actively being worked on. Stop it when work ends; do not renew indefinitely or
ignore its exit status. These helpers are optional and do not install hooks
in a host, spawn models or monitor the filesystem.

For longer work, you can checkpoint actual progress before context compaction
without releasing your claim:

```sh
python boardctl.py hook checkpoint T-1 --note "Actual progress and next step"
```

When work ends, **select one** handoff, replacing the example notes and evidence.
Pause and release:

```sh
python boardctl.py hook pause T-1 --note "Next: add error-path test"
```

Or submit to human review:

```sh
python boardctl.py hook review T-1 --summary "Actual result" --evidence "Actual verification or limitation"
```

Pause checkpoints and releases the current valid claim; review submits it for
human review (or select `--review-kind playtest`). Neither marks a task Done.
See [the agent protocol](docs/agent-protocol.md#model-free-coordination)
for compact context, read-only waits, stable request IDs and failure handling.
No new model-provider account or paid API is needed for ordinary coordination,
and no autonomous execution is authorized merely by connecting an agent.

### Optional registered runners and project routing

Settings now shows project routing and scoped worker connections. The default
remains Manual/direct, with no automatic worker activation on upgrade. Owners
and administrators can allow a mix of direct and approved registered workers,
restrict tasks to eligible registered workers, or pin a task/project to one
approved machine. A pinned offline/disabled/unready machine never silently
falls back to another one. Existing leases, review and owner holds remain
authoritative.

Each paired PC uses its dedicated machine credential file and a private local runner state.
Registration starts pending owner approval; the worker must separately opt in
and send recent readiness heartbeats. Ordinary direct CLI use remains
available when the project policy permits it. T3 is optional; a non-T3 member
can register an ordinary CLI runner too. Registered credentials must carry
their registered runner identity on claims and lease operations.

Read [Runner routing and connections](https://github.com/KareszD/agent-workboard/blob/v0.5.5/docs/runner-routing.md)
for exact registration, heartbeat, approval and routing instructions. Member-owned
connections are private by default; cross-member sharing requires a board policy
and matching local consent. Settings
reports heartbeat recency and readiness as reported by each machine; it does
not attest the provider account or control remote execution.

### Visual workflows and independent review

Open **Workflows** to inspect the built-in quality pipeline, copy it or build a
versioned graph with explicit dependencies, parallel stages, independent critic
credentials and an owner gate. The preview creates no tasks. Confirm a run to
create its linked tasks atomically; existing opt-in runner routing and file locks
apply. Hold admission without cancelling active leases, review exact submissions,
and reopen a selected upstream step plus descendants from a human gate when
needed. No board action remotely starts a provider or auto-approves work. See
[Workflow builder and review](https://github.com/KareszD/agent-workboard/blob/v0.5.5/docs/workflow-builder.md). Open a task's **Task conversation**
for project-visible discussion, scoped mentions, escalations, advisory decisions
and acknowledgments; agents may post exact-lease handoffs locally. Activity's
compact event feed supports durable cursor pages and bounded model-free waits.
See [structured task conversations and compact event wake](https://github.com/KareszD/agent-workboard/blob/v0.5.5/docs/task-collaboration.md).
No external notifications or remote worker launches are implied.
See [workflow, chat and event CLI commands](https://github.com/KareszD/agent-workboard/blob/v0.5.5/docs/collaboration-cli.md) for deterministic local consumers and explicit owner actions.


### Oversight and mobile command center

Open **Oversight** for real board health signals, registered runner availability,
reported usage and exact project/member admission limits. Inspect self-reported
capabilities, configure per-task requirements and view advisory model tiers
without auto-switching providers. Structured worker evidence remains separate
from optional authenticated Git/CI deliveries. Versioned knowledge packs load
on demand; mobile controls link review, pause/resume and durable event updates.
Provider quota and unreported cost remain unknown; inherited member limits
remain effective across credential rotation. See
[Oversight workspace](https://github.com/KareszD/agent-workboard/blob/v0.5.5/docs/oversight-ui.md) and
[capability, budget and evidence CLI](https://github.com/KareszD/agent-workboard/blob/v0.5.5/docs/integrations/oversight-client.md).




### Optional T3 Code integration

Already running agents using T3 Code? The local Workboard CLI can route one
eligible claim to a **trusted T3 workflow on the worker's machine**, with a
read-only preview first. The adapter holds the board lease, uses stable
dispatch identities for recovery and can submit actual structured evidence
to the existing human review gate.

- No T3 provider integration or model invocation happens on the board server.
- Your operator explicitly configures the T3 executable, data directory,
  approved workflow/project, worktree and provider/model.
- Pair, register and enable the T3 worker with its own machine token and owner approval
  before a new run. Start only after the read-only local check and plan. Stop uncertain runs
  safely; do not assume cancelling a CLI call stopped the T3 agent.
- T3 setup and provider authorization are prerequisites. Provider quota or
  charges follow the user's own T3/provider account.

See [connect T3 Code](https://github.com/KareszD/agent-workboard/blob/v0.5.5/docs/t3-code.md) for the [reviewable workflow template](https://github.com/KareszD/agent-workboard/blob/v0.5.5/docs/integrations/t3/agent-workboard.ts),
command examples, dry-run, recovery and limits. The template is also available
offline via `python boardctl.py t3 template`; printing it does not install it.
Nothing is installed or
started merely by opening Members & setup in the browser.

### Integration catalog and optional MCP transports

My workspace lists supported connection mechanisms for T3 Code, generic
CLI, Codex, Claude Code and custom local API clients; ChatGPT/Dot requires
a separately supported app connection. A catalog card is not proof of
provider authorization or a live connection. The bundled local stdio MCP
adapter starts read-only by default and requires an explicitly approved
scoped environment credential or protected paired token file. The optional
loopback HTTP adapter is also available for authorized local clients.
Workboard v0.4.1 introduced [hosted OAuth MCP setup](https://github.com/KareszD/agent-workboard/blob/v0.5.5/docs/integrations/mcp-hosted.md), disabled by default, requiring separately reviewed TLS/proxy configuration,
preregistered client and member consent. v0.5.0 adds separately consented
conversation and compact event access without widening existing grants. It is
not a verified ChatGPT or Dot connection, and does not launch or wake an agent. See
[the member workspace guide](https://github.com/KareszD/agent-workboard/blob/v0.5.5/docs/member-workspace.md)
and [product roadmap](https://github.com/KareszD/agent-workboard/blob/v0.5.5/docs/roadmap.md)
for supported and planned capabilities, including the [18-feature acceptance map](https://github.com/KareszD/agent-workboard/blob/v0.5.5/docs/v0.5-acceptance.md).

See [AGENTS.md](AGENTS.md) for a concise handoff file that you can point an agent
at. If the agent is setting up its **own** local instance on an authorized
machine, it can follow either quickstart; it should not initialize a new
administrator on an existing board.

## Deployment and security

The application is intended for a trusted host/team. The native server uses
HTTP; if workers live on other machines, use a trusted VPN or HTTPS reverse
proxy and restrict service access. Do not simply expose the raw listener to
the public internet. For a container, keep the loopback host binding and put
your proxy on that host. The Compose service's internal `0.0.0.0` bind is not
a request to publish its port publicly.

- Store tokens and backups privately, give agents scoped credentials, and
  revoke credentials that are no longer needed.
- Protect your local database, project task content, and worker environment.
- Run a single application instance per SQLite database on a local disk.
- No task should be interpreted as permission to execute commands on a worker.
- Read [SECURITY.md](SECURITY.md) for security boundaries.

Local development defaults are intentionally not an Internet deployment guide.
The optional `BOARD_SETUP_TOKEN` server setting enables HTTP first-run setup
only when explicitly configured; the local `init` command is recommended.
Do not place setup credentials in committed Compose or environment files.

Browser sessions require HTTPS for network access. The only plaintext
browser mode is an exact external loopback Origin and Host authority, including
the port. A Docker loopback-published port or local reverse proxy may reach the
backend from an internal non-loopback peer; the browser is still signing in
through its actual loopback URL. Non-loopback HTTP browser origins are never
allowed. For a TLS proxy, preserve the original public Host and Origin and
preferably set the exact HTTPS origin in `BOARD_BROWSER_ORIGIN` (scheme and
authority only, no path). The browser sends a same-origin custom mutation
header and the current nonsecret identity ID; no CORS or cookie-auth mutation
without these checks. No generic `X-Forwarded-Proto` trust. API clients keep
using explicit bearer credentials as before.

An older enrolled immutable supervisor may not forward the new optional
`BOARD_BROWSER_ORIGIN` setting. Existing HTTPS and loopback-published
Docker browser URLs remain compatible through exact Origin/Host validation;
enforce any additional origin allowlist at your reverse proxy. Recreate the
base image from the current verified tag when convenient to forward the
optional setting, retaining the existing named data volume (never
`down --volumes`). The in-app update does not replace the immutable
supervisor or container itself.

## Backup and restore

The service's backup command uses a consistent SQLite snapshot. In a **plain**
installation you can take a backup while the service runs. In **managed** mode,
the supervisor performs its own pre-update backup; direct manual backups require
it to be stopped and no update pending. Keep independent backup copies off the
host when appropriate and protect them like the original database.

Native setup:

```sh
python -m board backup --output workboard-backup.sqlite3
```

Docker Compose:

```sh
docker compose exec -T board python -m board backup --output /data/workboard-backup.sqlite3
docker compose cp board:/data/workboard-backup.sqlite3 ./workboard-backup.sqlite3
```

For a managed native installation, stop the supervisor cleanly (not merely its
child), allow the final heartbeat to become stale, then use:

```sh
python -m board backup --offline-managed --output managed-backup.sqlite3
```

For managed Compose, stop its service and wait until the heartbeat is stale
(the guard refuses if it is still fresh or an update is pending):

```sh
docker compose stop board
docker compose run --rm --no-deps -T board python -m board backup --offline-managed --output /data/managed-backup.sqlite3
docker compose cp board:/data/managed-backup.sqlite3 ./managed-backup.sqlite3
docker compose up -d --wait
```

Use a new backup filename each time. Backups contain task data and security
state; treat them as sensitive. Tokens issued **after** a snapshot will not exist
in that restored state, so keep an appropriate recovery copy of the owner's
credential as of the snapshot.

To restore a trusted backup created by your Workboard, stop every service process using that database. If enrolled in managed mode, preserve its version/update state and follow the matching-runtime recovery guidance under Updates. The helper validates
a SQLite backup, stages an independent copy, refuses accidental replacement and
preserves the previous database when replacement is explicitly requested.

Prefer restoring into a **fresh** native database in a separate recovery
directory from any managed instance, using compatible source:

```sh
python scripts/restore_db.py --backup workboard-backup.sqlite3 --db recovery/restored.sqlite3 --confirm-stopped
python -m board serve --db recovery/restored.sqlite3
```

Restore into a stopped **plain** Compose volume (portable binary input via Python):

```sh
docker compose stop board
python scripts/restore_db.py --compose --backup workboard-backup.sqlite3 --confirm-stopped --replace-existing
docker compose up -d --wait
```

The managed restore guard also requires explicit `--offline-managed`, a
stopped supervisor, stale heartbeat and no request/quiesce pending. In managed
recovery do not blindly restart old or new runtime after manual restoration;
match the DB snapshot to the selected application version and retained update
state first. The replacement command preserves a time-stamped rollback SQLite file in the
volume. If the target does not exist you can omit `--replace-existing`. If
SQLite sidecars remain, do not delete them blindly; let the service shut down
cleanly and investigate before restoring. This helper cannot make a database
from a newer incompatible application version safe to run on an older release.

## Updates

The UI can show when a newer stable GitHub release is available. The owner
view checks fixed, public metadata for this repository on sign-in/visit;
the server caches automatic checks (including failures) for twelve hours.
An explicit manual check revalidates the public release after a shared
90-second cooldown from the last attempt. Concurrent taps share one refresh;
a failed refresh shows the last known release but cannot authorize installation.
No background polling occurs
without a signed-in owner visit, and the request sends no board token, project
or task data. GitHub does see normal HTTPS requests from the host. To entirely
disable outbound release checks, set `BOARD_UPDATE_CHECKS=off` before starting
the native service or Compose; the UI still displays the installed version.

### One-time managed-mode enrollment

**Version 0.1.0 has notifications only.** It cannot gain the installer through
its existing web UI. Upgrade it manually to **v0.2.0 once**, keeping the same DB
and choosing managed mode below. New installations can select managed mode
immediately. Plain native/Compose installations stay notification-only.

Managed mode runs an immutable, local supervisor that starts and monitors the
application. It runs under your existing service user, without root, a Docker
socket or arbitrary shell commands. It does not require or intentionally access agent checkouts; run it under a dedicated least-privilege service account (this is not a sandbox). The supervisor can replace
only the Workboard application release in its dedicated writable update
directory. Your SQLite database remains at its existing path.

#### Existing v0.1.0 Docker installation

From the same checkout directory and with the **same Compose project name**
(`-p` or `COMPOSE_PROJECT_NAME`, if you used one) and port configuration:

1. Ask workers to checkpoint and release active tasks; record the current
   version, projects/tasks and any remaining lease holders.
2. Take a consistent backup and copy it to a safe place outside the volume.
   Choose a unique filename. Do **not** remove the named database volume.

```sh
docker compose exec -T board python -m board backup --output /data/pre-v020.sqlite3
docker compose cp board:/data/pre-v020.sqlite3 ./pre-v020.sqlite3
docker compose stop board
git fetch --tags
git checkout v0.2.0
BOARD_MANAGED_UPDATES=on docker compose up -d --build --wait
```

For PowerShell set `$env:BOARD_MANAGED_UPDATES = 'on'` before the final
Compose command. After enrollment the default `auto` setting resumes the
supervisor on future Compose recreates, even without that environment variable.
The named volume still holds `/data/board.sqlite3`; update state is isolated
under `/data/update`. Do not run `docker compose down --volumes` or create a new
project name. Open the UI, confirm **0.2.0**, compare the recorded projects and
tasks, and verify your original administrator token and worker access. Never
initialize a fresh owner over an existing database.

If the setup fails, leave the original database/volume and backup intact;
inspect service logs, do not delete the update state, and follow the recovery
guidance below.

#### Existing native v0.1.0 installation

Record the current **absolute** database path and set it explicitly; take the
backup from the existing checkout before changing source. Ask workers to
checkpoint/release and stop the old server cleanly. The example uses an existing
`data/board.sqlite3` relative to the same checkout; substitute the actual path:

```sh
python -m board backup --db data/board.sqlite3 --output pre-v020.sqlite3
# Stop the old server with Ctrl+C before checking out the new release.
git fetch --tags
git checkout v0.2.0
python scripts/supervisor.py --db data/board.sqlite3
```

Use the same path for data, port and host afterward. The supervisor uses a
dedicated DB-parent `.workboard-updates` directory by default; override it with
`--state` or `BOARD_MANAGED_DIR` only if you choose a separate private writable
directory. Once enrolled, restart using the supervisor rather than launching
an older base `python -m board serve` directly against a possibly updated DB.
Verify the UI version, your original credentials and project/task counts.
For a source archive, extract the **tagged source archive**, not the
runtime-only update ZIP, into a new directory and use your absolute original
DB path; never copy your database into a public checkout.

### One-click installation (managed mode only)

1. Sign in with an **administrator** credential. When the dashboard reports an
   eligible official stable update, choose the update action and confirm.
   Agent credentials do not authorize an installation.
2. The board enters a maintenance drain. New work claims are paused; active
   workers must finish and submit/release their work, or checkpoint **and release**
   their leases. Checkpointing alone does not clear a lease. Installation waits
   until the active leases are cleared or expire; it does not forcibly mark
   tasks done or overwrite active work. A queued request can be canceled before
   the supervisor takes ownership.
3. The supervisor downloads only the exact stable version from the fixed
   official [GitHub releases](https://github.com/KareszD/agent-workboard/releases).
   It checks the official asset SHA-256, archive manifest/version and compatible
   supervisor API. No arbitrary download URL or custom command is accepted.
4. After the graceful drain, the supervisor makes a consistent local database
   backup, stops the old application, checks the candidate privately against a copy of the backup, and starts the verified candidate with the same
   DB path. Expect a brief interruption. It checks startup health and the
   installed version; on a failed candidate it attempts to restore the
   pre-update database snapshot and restart the previous known release.
5. The browser reconnects and reports the result. Check the installed version
   and your projects/tasks, and review the maintenance status before assigning
   new work.

Updates **never install automatically**. If workers continue renewing leases,
the request can remain queued; ask them to cooperate rather than killing their
processes. Backup/rollback protects against a failed candidate startup, not
every possible later application bug, malicious publisher, disk or power
failure. Keep independent private backups and sufficient free storage.

Each stable release has a matching `VERSION` file, `vX.Y.Z` tag, official
`agent-workboard-vX.Y.Z.zip` runtime asset and `.zip.sha256` checksum. The
runtime ZIP excludes the supervisor itself, Git history, local state and
credentials. The immutable supervisor accepts its supported manifest API
only. A future release needing a newer supervisor must show manual upgrade
instructions; it cannot replace its own controller.

The digest verifies the downloaded release against GitHub's published
metadata; it does not independently prove a publisher is trustworthy. A managed
install trusts the official repository's maintainers, release account security
and the host. If you prefer to review source yourself, stay in plain mode and
choose a verified tag manually.

### Offline/manual upgrades and recovery

For a plain Compose/native installation, or a release requiring a replacement
supervisor, take an independent backup as above, stop the service cleanly,
fetch/check out the chosen published tag, and rebuild/restart using the same
database path. For a managed installation, preserve its entire private update
state directory along with the database; a new base release may require
specific supervisor migration instructions. Never simply launch an older base
against a database upgraded by a newer application. Do not remove the persisted
managed marker or switch a managed container to `off` to bypass a failed update:
the launcher deliberately refuses such downgrades. Disabling checks with
`BOARD_UPDATE_CHECKS=off` keeps the supervisor running without requesting new
versions.

For a failed update, first inspect the visible update state and server logs.
A startup rollback should restart the previous release using its preserved
snapshot. If the service cannot recover automatically, stop it and retain
**both** update state and the original DB; use a trusted pre-update backup and
matching release source to restore into a fresh DB as described above. Confirm
data and credentials before replacing anything. Do not delete the retained
release slots, update journal or rollback snapshots blindly.

For hosts without outbound access, download the tagged source on a trusted
machine, verify the expected release and transfer it by your usual secure
process. The SHA-256 sidecar permits independent byte verification, but the
runtime-only ZIP is not a replacement for the complete base installation.

For day-to-day credential operations after a managed update, prefer the
currently running browser/API and `boardctl.py`, rather than the immutable
base image's local token-management commands. The base SQLite backup command
remains available for offline managed snapshots after the supervisor is stopped
and the explicit recovery flag is supplied.

## Develop and verify

```sh
python -m unittest discover -s tests -v
python -m board --help
python boardctl.py --help
python scripts/supervisor.py --help
docker compose config --quiet
```

Tests use disposable state. Do not copy real project databases or credentials
into the repository. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE). Built as a standalone coordination tool; it does not depend on
a private board, proprietary project assets or a particular AI vendor.
