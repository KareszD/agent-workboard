# Changelog

## 0.5.9

- Let a project owner explicitly delegate ordinary Review decisions to an existing project-scoped agent credential. Reviewers must check the exact current submission, use a distinct credential, and cannot approve their own work. Keep Playtest, workflow gates, active claims, owner holds and unfinished prerequisites out of delegated review.
- Add Settings and CLI controls to grant and revoke this permission. Record normal approvals or rework decisions with the actual reviewer and submission reference; do not enable direct Done or change existing completion policies. The new delegation table starts empty.
- Improve per-agent setup and attribution with scoped credential identities so equally named agents remain distinguishable in Mission and review. No automatic credential creation or external provider calls.

## 0.5.8

- Show measured per-agent activity in Mission control: submitted attempts, independent decisions, direct completions, matched work/review wait, and reported token/cost coverage. Filter the existing activity timeline by agent without extra telemetry or model calls. Missing usage remains unknown; reported usage is not verified billing.
- Let explicitly opted-in local stdio MCP agents inspect the current project completion policy and complete their own eligible claim or selected non-active tasks only when the owner has enabled the relevant policy. Preserve strict review by default, lease/runner checks, atomic task selection, and existing hosted/HTTP grants; no automatic privilege changes.
- Distinguish direct completion and completion-policy events in the compact activity feed. This update adds no database tables and does not change existing project completion policies.

## 0.5.7

- Make human approval notes optional. Add explicit project completion policies: required review (the compatible default), own active claims, or project-scoped agents may mark tasks Done.
- Allow owner/admin and opted-in project agents to mark selected tasks Done atomically, respecting active lease receipts, owner holds, dependencies and workflow gates. Owner overrides require an explicit choice.
- Keep direct Done separate from independent approvals in task history, Overview, Mission and flow metrics. Preserve existing evidence and add only empty policy/audit tables on upgrade.

## 0.5.6

- Make connecting an agent a one-place, two-step flow. **Agents → Connect an
  agent** (also on Overview, Work queue and Setup) creates a project-scoped agent
  token once, then shows a copyable command that writes it to a private local
  `~/.workboard/agent.env` file and a short token-free prompt to paste into any
  coding agent. Connected agents appear immediately under Agents with status and
  a Revoke action.
- Simplify the main path: only Overview, Work queue, Review inbox and Agents are
  primary in the sidebar; the other tools live under a collapsed **More tools**
  group. The default "Manual / direct" routing bar is hidden until routing is
  configured.
- Review everything on the site: Review inbox now shows **Recent decisions**
  for finished work, and Work queue caps the Done column at the 20 most recent
  tasks with an explicit "Show all" toggle so large boards stay fast.

## 0.5.5

- Redesigned web UI around the daily review loop. Grouped sidebar, mobile
  bottom tab bar with a More sheet, command palette (Ctrl/Cmd+K), `/` to search
  the queue, and Back/Forward between views.
- Overview leads with what needs a person (reviews, blocked or held work,
  expired leases), adds a first-run checklist, and moves metric caveats under
  "About this data". Counts and agent leases use one consistent model.
- Review inbox shows submitter, submission time, summary and evidence with
  inline Approve and Request rework; the task drawer puts evidence above the
  brief and renders a task activity timeline.
- Setup opens with a three-step quickstart; legacy tokens, hooks and T3 Code
  are still available below. Light/dark theme polish, 12px minimum UI text and
  Activity puts its history before the advanced cursor tools.
- Add read-only `GET /api/v1/projects/{project}/review` (full submissions
  awaiting a decision, oldest first) and `GET .../tasks/{task}/activity`
  (compact task timeline). Both run query-only, redact recognizable credentials
  and lease receipts, and require no schema change.
- Slim README; deep deployment, backup and managed-update guidance moved to
  `docs/operations.md`. Add `docs/design-review.md` and the opt-in Chrome
  smoke `tests/browser_unslop_smoke.py`.

- Fix manual update checks so an explicit owner/administrator refresh can
  revalidate the fixed public release after a shared 90-second cooldown,
  without waiting for the twelve-hour automatic cache. Concurrent taps share
  one attempt. Ordinary views remain cache-only.
- Preserve the last known release on failed checks while blocking installation.
  Truncated or malformed responses and unexpected fetch failures consume the
  cooldown and invalidate stale update eligibility. No schema changes; managed
  update verification, maintenance and private compatibility gates are unchanged.

## 0.5.4

- Add **Mission control**: scoped live board/hook timeline, paged history, worker and lease signals, and 24-hour measured delivery, latency, queue age and reported token/cost coverage.
- Optional coalesced counters work through the existing CLI with exact lease/runner checks. The T3 bridge can report a verified terminal workflow transition without revealing provider data or starting additional work. See [Mission control](docs/mission-control.md).

## 0.5.3

- Add an original project Overview landing page with current status, distinct
  recorded agent/task submissions, verified final approvals, worker leases,
  six-hour local-time delivery actions and legacy transition separation.
- Add explicit owner-recorded consultation batches and curated task evidence.
  Imported unstructured receipts are not inferred provider usage. External
  links never auto-fetch; optional existing image adapters preserve scoped access.
- Two additive empty tables; no existing task, credential, session or provider
  activation changes. Overview queries are bounded, read-only and fail closed.

## 0.5.2

- Prevent rare credential issuance collisions with reserved Workboard marker
  fragments. All opaque bearer, browser session, pairing, lease, MCP session
  and hosted OAuth payloads use bounded rejection sampling from 32 CSPRNG
  bytes; existing authentication and metadata redaction stay unchanged.
  No credential rotation or schema migration is required. If a previously
  issued response was redacted/unusable, reissue through the authorized path.
- Use the actual bounded atomic writer in the synthetic supervisor heartbeat
  fixture so Windows read-handle contention cannot silently stop the fixture.
  Existing gate/freeze/rollback checks stay strict.

## 0.5.1

- Stabilize the signed-webhook partial-body and total-deadline security fixture
  on Windows: observe real reads, stop sending before intentional socket
  closure, and verify decreasing remaining timeout and fail-closed behavior.
  No runtime behavior, schema, security policy or integration activation
  changes from 0.5.0.

## 0.5.0

- Supervisor command center for stale/quiet leases, blocked work, independent
  review gates and repeated rework or expiry. Responsive desktop/mobile views,
  owner pause/resume of new admission, and scoped in-app unread event cursor
  with explicit mark seen. No external push notification or automatic revoke.
- Scoped runner capability profiles and task resource constraints, bounded
  matching with existing owner approval, private sharing, route, workflow and
  lease gates. Lowest compatible self-reported model tier and conservative
  higher-tier advice are ordinal recommendations, not pricing, provider
  entitlement or automatic execution.
- Project and stable-member admission policies for concurrency and current UTC
  reported tokens/cost. Declared active estimates count conservatively in
  addition to measured reports. Historical human credential caps survive
  adoption, rotation and pairing; owner-only explicit clearing. Unknown cost
  and provider quota remain unknown. Existing leases can finish and report.
- Exact fenced incremental usage and typed self-reported test/commit/PR/artifact
  evidence; immutable versioned project knowledge packs; scoped CLI inspection
  and reporting. Credential-shaped metadata and copied current lease receipts
  are rejected without leaking values; historical visible imports are
  redacted without rewriting audit rows.
- Optional operator-configured GitHub-compatible signed delivery endpoint,
  exact repository/commit and optional PR linkage, replay-safe normalized
  event records, current-secret verification after bounded body reads.
  Disabled without local configuration; signed origin is separate from
  self-reported evidence and is not an independent provider API verification.
- Bounded task conversation reads, compact event feed and explicitly confirmed
  discussion posts through local MCP. Hosted OAuth requires additional explicit
  conversation.read/write scopes; old grants retain their original catalog,
  and malformed/unconfirmed writes cannot request scope step-up. No remote
  claim, handoff, provider launch or cloud Dot wake.
- Additive eight-table oversight/Git migration; preserve existing member,
  workflow, chat, runner, session, credential, lease and review data. New
  policy/profile/evidence/knowledge/Git records are empty by default. Hosted
  OAuth and signed Git integrations remain off until separately configured.

## 0.4.1

- Optional loopback HTTP MCP and opt-in hosted OAuth/MCP routes, with exact
  registered public client, S256 PKCE, scoped human member consent, revocable
  grants and short-lived access credentials. Hosted remains disabled by default;
  upgrading does not start a listener, register a connector or wake a Dot.
- Hosted reads are query-only and project current lease expiry without reaping;
  confirmed writes create only ready task requests or comments under the actual
  requester member. Stable member/project/client replay fences survive human
  credential replacement; provider launch, claim/renew and owner gates remain
  unavailable to the hosted connector.
- Accurate grant authorization and access-token status, secure same-origin
  consent and revocation, and trusted exact reverse-proxy prefixes. Explicit
  separate operator deployment is required; installing the release does not
  establish an external provider connection.
- OAuth credential format rejection and redaction at ordinary task, evidence,
  chat, runner, CLI and local agent boundaries. Default disabled managed update
  and rollback preserve existing data and do not create OAuth tables.

## 0.4.0

- Versioned reusable workflow DAGs with independent implementation, test,
  critic and fix steps, plus explicit human approval. Preview, start, hold,
  resume and review use the existing scoped tasks, claim leases and locks.
- Structured task discussions, handoffs, mentions and escalation records,
  with scoped actor identity and durable compact event cursors. Bounded
  model-free long waits preserve admission and revocation behavior. New
  deterministic CLI workflow, chat and event commands preserve the same scoped
  credential, explicit owner confirmation and exact lease proof boundaries.
- Visual workflow builder, run progress and owner gates, plus task-level
  collaboration in the browser. Templates do not remotely execute commands,
  launch providers, automatically reassign work or deliver external mentions.
- Additive data migration preserving all existing member, credential, session,
  task and runner data. Built-in templates are read-only definitions; no
  workflow runs, messages or workers are created on upgrade.

## 0.3.0

- Explicit member profiles, project-scoped membership grants and one-time
  machine pairing for separately scoped Agent credentials. Existing legacy
  credentials and remembered browser sessions remain unchanged until an
  authorized, deliberate profile adoption or invitation.
- Optional locally protected machine credentials and explicit runner sharing
  consent; personal runners cannot silently accept other members' work.
- Optional dependency-free local MCP stdio adapter and truthful integration
  catalog, with read-only default and explicit scoped write opt-in. The
  adapter does not open a port, remotely wake agents or launch providers.
- Additive data migration preserving existing task history, routing, media
  and credentials. No automatic registration, provider launch or credential
  issuance occurs on upgrade.

## 0.2.5

- Project-scoped runner registration and routing settings for approved execution
  hosts. Routing remains opt-in, with no automatic worker/provider activation
  or credential issuance on upgrade; existing manually managed workers still work.
- Optional runner-aware agent coordination and the existing lease, dependency,
  file-lock, maintenance and human-review boundaries.
- Additive database migration with existing task history, credentials and
  remembered browser sessions preserved by the managed updater.

## 0.2.4

- Optional local T3 Code adapter for an explicitly authorized worker:
  read-only connection check and dispatch plan, one eligible compact
  claim with a durable keyed workflow run, status, recovery and stop.
  Workboard continues to own task eligibility, the lease fence and
  human review; no server-side agent launcher or model-provider integration.
- Reviewed source-only T3 workflow template with trusted local checkout,
  worktree and provider configuration, bounded structured evidence output,
  no automatic triggers or resumes, and fail-closed unconfigured/invalid
  input behavior. The browser provides setup commands without executing them.
- Private durable adapter reconciliation state, scoped board access,
  credential-free workflow input, and mandatory review/playtest handoff.
  No automatic T3 installation, provider sign-in, approval, push or deployment.
- Offline template contract regression and T3 adapter tests in CI/release
  gating. Existing API, database schema, browser sessions and immutable
  managed updater compatibility are unchanged.

## 0.2.3

- Model-free agent coordination: scoped compact task context, bounded
  read-only long waits and atomic claims, with explicit request
  replay protection and the existing lease, dependency and file-lock fences.
- New zero-dependency CLI `context`, `wait`, `wait-claim`,
  `claim-compact` for request reconciliation, `lease-watch` and
  optional, deterministic lease-check, checkpoint, pause and review hooks.
  Idle polling, lease renewal and handoff bookkeeping need no language-model
  calls; runners stay owner-controlled and no arbitrary remote commands run.
- Offline reusable agent skill via `boardctl.py skill`, source-checkout
  skill file, and concise credential-free browser setup guidance. Existing
  scoped access, human review and owner-hold boundaries remain enforced.
- Bounded per-principal waits and global capacity, no agent waits during
  managed maintenance drain, and pre-update handoff/rollback compatibility.
  Existing data, browser sessions and bearer API contracts remain compatible.

## 0.2.2

- Persistent browser sign-in on personal devices, using hash-only opaque
  HttpOnly browser sessions scoped to the original API credential. No raw
  access token in browser storage. Remember preference, token change and
  verified sign-out in Settings on desktop and mobile.
- Browser session expiry/renewal, immediate parent-token revocation, strict
  same-origin cookie mutation checks and cross-tab identity fencing. Existing
  explicit bearer CLI/API contracts and managed update admission are preserved.
- HTTPS/path-prefix and pinned loopback development configuration guidance;
  regression coverage for browser restart, account switch, revocation,
  session persistence, CSRF, freeze/rollback and container recreation.

## 0.2.1

- Administrator-only **Invite member** flow from the desktop and mobile
  toolbar: choose one project, a name, and a least-privilege Viewer or Agent
  credential. One-time token reveal and separate credential-free sign-in
  and worker setup instructions.
- **Members & setup** surfaces active/revoked access, revocation and an
  explicitly separate advanced credential flow. Existing bearer API and
  SQLite token hashing are unchanged.
- Same-origin mount-aware copyable board/CLI URLs, no tokens in URLs,
  no automatic send or token creation retry, and stale-session protection
  for asynchronous token issuance.
- Managed update status no longer reports completion, cancellation or rollback
  as resolved while durable admission controls are still clearing. Browser
  remains locked until the actual server is ready; immutable supervisor
  commit/recovery and SQLite backup ordering are unchanged.

## 0.2.0

- Explicitly enrolled native and Docker supervisor for administrator-triggered
  one-click official stable releases. Existing v0.1.0 users perform one manual
  migration to v0.2.0; plain mode still offers notification-only updates.
- Maintenance drain preserves active worker leases and blocks new claims until
  safe handoff. Supervised restart uses the existing SQLite database, with a
  consistent pre-update backup and startup-health rollback to the previous
  release on supported candidate failure.
- Deterministic runtime-only release ZIP and SHA-256 sidecar, manifest file
  hashes and supervisor API compatibility checks. GitHub asset digests are
  verified before a draft is made stable; the immutable base controller is
  intentionally excluded from managed update archives.
- Durable managed-mode enrollment in Compose and guards against launching a
  stale immutable base or performing manual DB operations during an update.
- README enrollment, maintenance, recovery, offline and versioning guidance.

Installation remains administrator-triggered; there is no unattended
installation, arbitrary remote execution or integrated agent runner. Managed
mode trusts the official release publisher and retains an offline/manual path.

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
