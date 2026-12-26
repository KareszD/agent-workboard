# Security

Agent Workboard is a self-hosted coordination service, not an execution sandbox
or an internet-facing identity provider. A task may contain untrusted text from
other participants; the board does not grant a task author permission to run
commands on a worker's machine. Agents must validate task scope and obey their
host's access and approval policy.

## Deploy safely

- The provided Compose configuration binds only to the loopback interface.
  Native mode also defaults to loopback. Keep that default on personal machines.
- For access from other hosts, use an authenticated VPN, tunnel, or HTTPS reverse
  proxy with authentication, rate/connection/time limits and request-body limits where appropriate. Terminate TLS before sending bearer
  credentials on anything other than a trusted local connection. Do not expose
  the raw HTTP listener as an anonymous public service.
- Initialize the first administrator from the installed machine. No shared or
  default token is shipped. Record newly issued credentials securely; never
  copy them into source control, task descriptions, screenshots, logs or chat.
- Issue separate, project-scoped agent credentials to workers; grant the admin
  credential only to trusted human operators. Revoke compromised credentials and
  issue replacements. Treat database backups as private task content and sensitive
  security material. Restore only trusted Workboard backups from your own instance.
- Keep the host, Python runtime and base image updated; stop the service before
  restoring a database and take a backup before upgrading.
- Keep a single service instance per SQLite database on a local disk. Do not
  mount Docker sockets, credential folders or a worker's checkout into the board.

## Managed release installation

Managed mode is explicit local enrollment. It gives the immutable supervisor
permission to replace only the Workboard application runtime with a verified
official stable release, after an authenticated administrator deliberately
requests installation. Never grant that administrator credential to an agent.
Plain/manual mode retains the update notice without an installer.

- Metadata and asset requests are restricted to the official repository and
  expected release names. The updater validates the GitHub-published ZIP
  SHA-256, the companion checksum when present, the manifest, exact paths and
  supervisor compatibility. It refuses incompatible or malformed assets and
  arbitrary URLs or commands. The controller itself is not in the mutable ZIP.
- A digest is integrity evidence, not an independent code-signing guarantee.
  Managed mode trusts the official publisher and their GitHub account. If you
  require independent source review, do not enroll; choose and review a tag
  manually. Protect GitHub maintainer credentials and build workflows.
- The supervisor uses the existing non-root service account; its dedicated
  private update directory contains application slots, journal/control files
  and SQLite backup snapshots. It does not need privileged container access,
  Docker socket, shell access to workers or arbitrary host paths. Do not mount
  extra credential/work directories into the service.
- Maintenance drains active leases and pauses conflicting operations. Do not
  circumvent the drain, mutate database/control files externally, start the
  old base against a newer managed database, or bypass the offline recovery
  guard. Stop the supervisor and wait for its heartbeat to become stale
  before manual backup/restore; use `--offline-managed` as documented.
- Keep independent backups, compatible base sources and sufficient disk space.
  Rollback is a startup-health recovery mechanism, not a guarantee against
  malicious publisher code, host compromise, every later migration bug or all
  storage/power failures. In uncertain recovery, retain all state and seek
  trusted operator guidance rather than deleting files.

## Report a vulnerability

If GitHub private vulnerability reporting is enabled, use the repository's
**Security** tab to send a confidential report. Otherwise, contact a repository
maintainer privately. Include affected revision, impact and minimal reproduction
using your own local instance. Do not include production tokens or user data.
Please do not create a public issue containing an exploitable secret or detailed
reproduction before maintainers have had an opportunity to address it.

The repository is community software, provided as-is; there is no security SLA.
