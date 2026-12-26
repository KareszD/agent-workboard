# Agent Workboard

[![CI](https://github.com/KareszD/agent-workboard/actions/workflows/ci.yml/badge.svg)](https://github.com/KareszD/agent-workboard/actions/workflows/ci.yml) · [Stable releases](https://github.com/KareszD/agent-workboard/releases/latest) · [MIT License](LICENSE)

**A project board built for people supervising autonomous agents.**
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

- **One work queue for a crew:** priorities, dependencies, explicit touch scopes,
  claims and leases help prevent two agents taking the same task or editing the
  same declared file simultaneously.
- **Pause and recover:** checkpoint and release a task so another worker can
  continue rather than guessing what was done.
- **Human approval:** submit results for review or owner-operated playtesting;
  approve or request rework explicitly. A handoff is not a test result.
- **Agent-first access:** a small stdlib Python CLI and versioned API designed for
  machine-readable answers and actionable errors.
- **Your server, your data:** project-scoped agent tokens and a local SQLite
  database. Use Docker Compose or plain Python, without an AI-provider account.

This is not an integrated agent runner, code sandbox, remote shell or automated
deployment system. The board does not execute tasks, invoke models, inspect
worker repositories, install updates, or confer permissions on the worker's host.
File-touch locks coordinate declared paths among cooperating clients; they are
not filesystem enforcement.

## Quickstart

### Option A — Docker Compose

Install Docker with a current Compose v2 release. Clone the repository and run:

```sh
git clone --branch v0.1.0 https://github.com/KareszD/agent-workboard.git
cd agent-workboard
docker compose up -d --build --wait
docker compose exec -T board python -m board init --name owner
```

Use the published tag you intend to run (this guide corresponds to v0.1.0).
If your Compose lacks the `--wait` flag, upgrade Compose or check the health
endpoint manually after starting.

The last command initializes the first administrator and prints its token as JSON
**once**. Copy it privately to a password manager or another appropriate secret
store. Do not paste it into a task or commit it to source control. Open
[http://127.0.0.1:8765](http://127.0.0.1:8765) and authenticate with the token.

The repository's CI runs a real Docker startup, first-run initialization and
restart/persistence check; consult its current results for the tagged release.
Native setup is also available if you cannot run Docker.

The service runs as a non-root container user, with a named volume for all
database state. It publishes only to the loopback interface. Later restarts and
normal `docker compose down` preserve the volume; removing volumes deletes
state and should not be an ordinary shutdown.

If another process owns port 8765, use a different local port:

```sh
BOARD_PUBLIC_PORT=8876 docker compose up -d --build --wait
```

On PowerShell, set `$env:BOARD_PUBLIC_PORT = '8876'` before the Compose command.
Use the same alternate port in your browser and CLI URL.

### Option B — Python, without Docker

Python 3.11 or newer is sufficient; there are no required pip packages.
After cloning the repository, from its root:

```sh
python -m board init --name owner
python -m board serve
```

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

Issue a separate project-scoped token for each worker. On the machine running the
service:

```sh
python -m board token --name docs-worker --role agent --project demo
```

For Docker, use:

```sh
docker compose exec -T board python -m board token --name docs-worker --role agent --project demo
```

Give the worker its own token securely. Do not share the administrator token.
The CLI also supports administrator-managed token operations; see
`python boardctl.py --help` and the [agent protocol](docs/agent-protocol.md).

### Agent or worker

An existing worker does **not** need the server or Docker on its machine. It
needs Python, the standalone `boardctl.py` from the same release, a reachable
service URL, a project ID and its scoped token. Configure the process
environment; don't keep the credential in a task or repository file.

```sh
export BOARD_URL=http://127.0.0.1:8765 # replace with assigned reachable HTTPS/VPN address
export BOARD_PROJECT=demo
read -r -s -p "Worker token: " BOARD_TOKEN; echo; export BOARD_TOKEN
python boardctl.py doctor
python boardctl.py next
python boardctl.py claim-next --lease-seconds 900
```

Read the returned task ID, lease ID, scope and acceptance criteria. Use the
actual lease with heartbeat, checkpoint, release or submit. Do not assume the
task ID in an example is yours, or claim work merely because it appears on a
screen. Before returning a result, verify the agreed acceptance criteria and
attach honest evidence. Follow the [agent protocol](docs/agent-protocol.md) for
exact commands, errors and human review.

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

## Backup and restore

The service's backup command uses a consistent SQLite snapshot. You can take
a backup while the service is running. Keep backups off the host when
appropriate and protect them like the original database.

Native setup:

```sh
python -m board backup --output workboard-backup.sqlite3
```

Docker Compose:

```sh
docker compose exec -T board python -m board backup --output /data/workboard-backup.sqlite3
docker compose cp board:/data/workboard-backup.sqlite3 ./workboard-backup.sqlite3
```

Use a new backup filename each time. Backups contain task data and security
state; treat them as sensitive. Tokens issued **after** a snapshot will not exist
in that restored state, so keep an appropriate recovery copy of the owner's
credential as of the snapshot.

To restore a trusted backup created by your Workboard, stop every service process using that database. The helper validates
a SQLite backup, stages an independent copy, refuses accidental replacement and
preserves the previous database when replacement is explicitly requested.

Restore into a **fresh** native database from the checkout:

```sh
python scripts/restore_db.py --backup workboard-backup.sqlite3 --db data/restored.sqlite3 --confirm-stopped
python -m board serve --db data/restored.sqlite3
```

Restore into the stopped Compose volume (portable binary input via Python):

```sh
docker compose stop board
python scripts/restore_db.py --compose --backup workboard-backup.sqlite3 --confirm-stopped --replace-existing
docker compose up -d --wait
```

The replacement command preserves a time-stamped rollback SQLite file in the
volume. If the target does not exist you can omit `--replace-existing`. If
SQLite sidecars remain, do not delete them blindly; let the service shut down
cleanly and investigate before restoring. This helper cannot make a database
from a newer incompatible application version safe to run on an older release.

## Updates

The UI can show when a newer stable GitHub release is available. The owner
view checks fixed, public metadata for this repository on sign-in/visit;
the server caches the result (including failures) for twelve hours. There is
also a manual check, which may reuse that cache. No background polling occurs
without a signed-in owner visit, and the request sends no board token, project
or task data. GitHub does see a normal HTTP request from the host. To entirely
disable outbound release checks, set `BOARD_UPDATE_CHECKS=off` before starting
the native service or Compose; the UI still displays the installed version.

**The board never installs updates or runs commands on your host.** It points
to the [official releases](https://github.com/KareszD/agent-workboard/releases)
and the operator chooses when to upgrade. Each stable release has a
matching `VERSION` file and a `vX.Y.Z` tag.

### Upgrade a Git/Compose installation

1. Save a consistent backup as shown above and copy it somewhere private
   outside the application volume. Record the current installed version.
2. Check release notes for migration instructions. Use the same checkout path
   and Compose project name so the named volume remains attached.
3. Replace `vX.Y.Z` below with the **actual published stable tag** you choose:

```sh
docker compose stop board
git fetch --tags
git checkout vX.Y.Z
docker compose up -d --build --wait
```

Open the UI, confirm the installed version and verify your projects/tasks. If
you have local tracked modifications, keep them in a separate branch and
resolve conflicts intentionally rather than forcing checkout.

### Upgrade a native Python installation

Take the backup, stop the existing service cleanly, fetch and check out the
chosen tag, then restart with `python -m board serve` using the same DB path.
For a source archive, extract the tagged archive into a new directory and point
the new process at the **absolute path** of your existing database. Keep your
backup and the old source version. If rollback is required, restore a compatible
pre-upgrade snapshot rather than simply running incompatible old code against
the newer database.

## Develop and verify

```sh
python -m unittest discover -s tests -v
python -m board --help
python boardctl.py --help
docker compose config --quiet
```

Tests use disposable state. Do not copy real project databases or credentials
into the repository. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE). Built as a standalone coordination tool; it does not depend on
a private board, proprietary project assets or a particular AI vendor.
