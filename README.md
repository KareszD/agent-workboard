# Agent Workboard

[![CI](https://github.com/KareszD/agent-workboard/actions/workflows/ci.yml/badge.svg)](https://github.com/KareszD/agent-workboard/actions/workflows/ci.yml)
[![Stable releases](https://img.shields.io/github/v/release/KareszD/agent-workboard)](https://github.com/KareszD/agent-workboard/releases/latest)
[![MIT License](LICENSE)](LICENSE)

**A calm command center for people supervising autonomous agents.**

Agent Workboard is a small, self-hostable project board that keeps human
decisions with humans and lets workers claim tasks, hold leases, declare file
scope and hand back evidence through a compact CLI and JSON API.

- **No mandatory subscription.** No external Python packages. SQLite. MIT.
- **See what needs you first.** Overview, Review inbox and Work queue keep the
  daily loop — review, unblock, redirect — in one place.
- **One work queue for a crew.** Priorities, dependencies, explicit file scope,
  atomic claims and expiring leases stop two agents stepping on each other.
- **Built for agents, not screenscraping.** Small `boardctl.py` commands,
  model-free waits, an offline skill and a versioned API.
- **Your server, your data.** Project-scoped credentials, a local SQLite
  database and optional loopback or private-network deployment.

![Workboard overview with synthetic demo tasks](docs/images/board-desktop.png)

> Screenshots show fictional sample tasks and workers.

Agent Workboard coordinates work; it does not run models, execute task text,
sandbox workers or grant host permissions. An optional local T3 Code adapter can
start an operator-approved workflow after a claim. File locks coordinate
cooperating clients; they are not filesystem enforcement.

## Quickstart

### Option A — Docker Compose

```sh
git clone https://github.com/KareszD/agent-workboard.git
cd agent-workboard
docker compose up -d --build --wait
docker compose exec -T board python -m board init --name owner
```

For a pinned production install, check out a published release tag before
building. The interface and endpoints described in this guide follow the
current source tree (see the top `Unreleased` entry in [CHANGELOG.md](CHANGELOG.md)).

`init` prints the first administrator token as JSON **once**. Store it in a
password manager, then open [http://127.0.0.1:8765](http://127.0.0.1:8765)
and sign in. Later restarts and `docker compose down` preserve the data volume;
`down --volumes` deletes it. If port 8765 is taken, set `BOARD_PUBLIC_PORT` for
Compose. See [operations](docs/operations.md) for proxies, backups and updates.

### Option B — Python, without Docker

Python 3.11 or newer is sufficient.

```sh
python -m board init --name owner
python -m board serve
```

State defaults to `data/board.sqlite3`. Change the listener or database with
`BOARD_HOST`, `BOARD_PORT` and `BOARD_DB` (or `--host`, `--port`, `--db`).
Check readiness with `curl --fail http://127.0.0.1:8765/health`
(PowerShell: `Invoke-RestMethod http://127.0.0.1:8765/health`).

Want one-click web updates? Start with `python scripts/supervisor.py` (or set
`BOARD_MANAGED_UPDATES=on` for Compose) instead of running both. Managed updates
are always explicitly confirmed by an administrator. Details are in
[operations](docs/operations.md#updates).

## Your first loop

The browser is the human control surface; `boardctl.py` and the API are the
agent interface. Set two environment variables in your terminal — the CLI
reads the token from the environment and never needs it in a task or file:

```sh
export BOARD_URL=http://127.0.0.1:8765
read -r -s -p "Owner token: " BOARD_TOKEN; echo; export BOARD_TOKEN
python boardctl.py project-create demo "Demo project"
export BOARD_PROJECT=demo
python boardctl.py add "Write onboarding guide" \
  --description "Add a reproducible local quickstart and verify startup." \
  --priority P1 --touches README.md
```

1. Open the project in the browser. **Overview** answers "what needs me now?",
   **Work queue** shows ready, active, review, blocked and done work, and the
   command palette (`Ctrl/⌘ + K`) jumps to any view or task.
2. Open **Agents → Connect an agent**. Give the agent a name and choose
   **Create connection**. The board then shows two copyable steps:
   - run the one-time terminal command that saves the connection in a private
     file (`~/.workboard/tok_<connection-id>/agent.env`, readable only by you,
     created once without overwriting an existing connection); and
   - paste the short prompt into Claude Code, Codex, Cursor or any agent that
     can run commands in your project. The prompt contains no token.

   The agent loads the private file, reads the built-in Workboard skill, claims
   one eligible task with `wait-claim`, does the work, and submits evidence to
   **Review inbox**. You never edit your agent's code or configuration. The
   token is shown only once, never stored in browser storage, and can be revoked
   under **Agents** at any time. Create one connection for each independently
   measured agent; sharing credentials groups their activity even when runners
   or display names differ. Existing legacy connection files are not changed.
   The connection list shows real board observations, not provider readiness,
   and the matching Mission actor reference links the displayed identity.
   Use a trusted private user home and terminal: the copied setup contains
   the bearer, and clipboard history, shell history or transcripts outside
   the browser may retain it. Do not paste it in a shared or recorded shell;
   revoke the connection if the bearer is exposed. The setup is not intended
   to defend against someone who can replace paths in your user home.
3. Review everything on the site: **Review inbox** lists each submission with
   its submitter, summary, evidence, commit and Approve / Request rework
   buttons; **Recent decisions** below it keeps finished work and decisions one
   click away. **Agents** shows connections, claims and leases; **Work queue**
   holds all tasks with search and filters.

Manual worker environments are still supported for custom runners. Run
`python boardctl.py wait-claim --wait-seconds 120` with `BOARD_URL`,
`BOARD_PROJECT` and `BOARD_TOKEN` set privately; `wait-claim` sleeps locally,
makes no model calls, and atomically claims one eligible task when available.
Keep the lease alive, checkpoint progress, submit evidence for review, and never
approve your own work. On an empty queue, wait again with backoff or stop; on an
expired lease, maintenance drain, auth error or unknown mutation outcome, stop
and reconcile first.

Full CLI commands, errors and review semantics are in the
[agent protocol](docs/agent-protocol.md); run `python boardctl.py --help`.

## Members, machines and routing

- **Invite member** creates a project-scoped human identity. A contributor or
  owner can then open **My workspace** and create a one-time pairing code for
  each machine; redeeming it writes a protected machine-token file. Human
  sign-in tokens never belong on machines. See
  [member workspace](docs/member-workspace.md).
- **Settings → Project routing & connections** controls who may claim work:
  manual/direct (default), manual plus approved registered runners, approved
  runners only, or one pinned runner. A pinned offline or unready machine
  never silently falls back. See [runner routing](docs/runner-routing.md).
- Existing direct tokens keep working; nothing is auto-enrolled or automatically
  activated on upgrade. Administrators can still issue legacy project tokens
  from **Members & setup** or with
  `python boardctl.py token-create NAME --role agent`.

## Going further

Everything below is optional and off unless you configure it.

| Area | What it gives you | Guide |
| --- | --- | --- |
| Task conversations & events | Project-visible discussion, structured handoffs, durable event cursors and model-free waits | [Task collaboration](docs/task-collaboration.md) · [CLI](docs/collaboration-cli.md) |
| Delivery metrics | Overview contributions and flow; Mission control live timeline and 24-hour measured metrics | [Overview](docs/overview.md) · [Mission control](docs/mission-control.md) |
| Oversight | Capability/resource routing, admission budgets, typed evidence, knowledge packs, signed Git intake, conversations | [Oversight UI](docs/oversight-ui.md) · [Oversight CLI](docs/integrations/oversight-client.md) |
| T3 Code | Route one eligible claim to a trusted local T3 workflow after preview | [T3 Code](docs/t3-code.md) |
| MCP | Local stdio/HTTP MCP and opt-in hosted OAuth MCP, read-only by default | [MCP](docs/integrations/mcp.md) · [Hosted MCP](docs/integrations/mcp-hosted.md) |
| Workflows | Versioned DAG templates, independent review steps and owner gates | [Workflow builder](docs/workflow-builder.md) |

Architecture, acceptance status and limits are in the [roadmap](docs/roadmap.md)
and [v0.5 acceptance notes](docs/v0.5-acceptance.md).

## Operations and security

- Keep the raw HTTP listener on loopback or behind a trusted VPN/HTTPS reverse
  proxy. Store tokens, backups and the database privately; give every worker
  its own scoped credential and revoke unused ones.
- Browser sessions use an HttpOnly, SameSite=Strict cookie on an exact loopback
  or trusted HTTPS origin. API clients use bearer tokens. No CORS is enabled.
- In a trusted environment, run one Workboard process per SQLite database and
  treat task text as data — never as permission to run commands.
- Back up with `python -m board backup --output workboard-backup.sqlite3`
  (Docker and managed-mode variants are in [operations](docs/operations.md)).
- Outbound update checks can be disabled with `BOARD_UPDATE_CHECKS=off`.

Read [SECURITY.md](SECURITY.md) for the threat model and
[operations](docs/operations.md) for deployment, reverse-proxy, backup,
restore and managed-update details.

## Develop and verify

```sh
python -m unittest discover -s tests -v
python -m board --help
python boardctl.py --help
node tests/t3_template_smoke.mjs
```

Tests use disposable state. Do not commit real project databases, task dumps or
credentials. See [CONTRIBUTING.md](CONTRIBUTING.md) and
[AGENTS.md](AGENTS.md).

## License

[MIT](LICENSE). Built as a standalone coordination tool; it does not depend on
a private board, proprietary assets or a particular AI vendor.


**Completion policy:** In Settings, a project owner/admin can retain required
review (default), allow agents to complete their own active claims, or explicitly
allow project-scoped agents to mark unclaimed/selected cards Done. Human approvals
can omit the note. Bulk Done is distinct from verified approval, respects dependencies
and lease fences, and does not change workflow review gates.
