# Operations: deployment, backup and updates

This guide covers running Workboard beyond a local quickstart: network and browser
security, backups, restore and managed updates. For everyday use see the
[README](../README.md); for exact HTTP/CLI contracts see the
[agent protocol](agent-protocol.md).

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
- Read [SECURITY.md](../SECURITY.md) for security boundaries.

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
