# Changelog

## 0.1.0

First public version of a lightweight, self-hostable agent-first workboard.

- Projects and a task queue with priorities, dependencies, file-touch locks and
  expiring worker leases.
- Agent-friendly, machine-readable CLI, explicit checkpoint and handoff
  workflow, human review and a browser dashboard.
- Owner initialization and scoped agent credentials, persistent SQLite data,
  Docker Compose distribution and native Python setup.
- Consistent database backup and safe offline restoration.
- Installed-version display and an optional owner-visit check for a newer stable
  GitHub release, with operator-controlled upgrade steps.

This is a work coordination service, not an integrated agent runner. It does
not execute tasks, run shell commands, install updates automatically, or grant
workers permissions on their host. Features and security limitations are
documented in the README and security notes.
