# Oversight: mobile command center, admission and evidence

Open **Oversight** in the project navigation. The same workspace is available on
mobile and desktop. It is a project-scoped board snapshot, not an external
provider dashboard. Viewers can inspect the status available to their scope;
only owners/administrators can review profiles and edit admission policies,
requirements, Git links and knowledge versions.

## Command center and updates

- **Action center** shows submitted review/playtest work, expired leases,
  active leases without a heartbeat for the configured interval, blocked
  work, and repeated rework or expiry events. The server returns bounded task
  samples; open a task to inspect its current state. Quiet does not prove a
  worker is stuck. No lease is silently revoked by the dashboard.
- **Runner availability** distinguishes observed online heartbeat, approved
  ready and idle, active task, offline, pending approval and online not-ready.
  A paused, revoked or offline runner can still have a retained active task;
  connection admission controls remain in Settings. Local capability reports
  are not physical hardware or provider verification.
- **Review inbox** keeps exact workflow submission/gate decisions separate.
  Open a task or workflow gate to inspect evidence and approve/rework only
  when eligible. Nothing is auto-approved by these status displays.
- **Pause new claims** explicitly sets the project's maximum active claims to
  zero. Existing exact leases may finish, checkpoint and report; no provider
  process is cancelled. To resume, explicitly choose a new active-claim limit
  or remove that limit. Other project and member constraints continue to apply.
- **Updates** uses the durable compact event feed. Read pages, start at the
  latest cursor explicitly, replay from beginning, or perform a bounded wait
  up to ten seconds. These are model-free reads, not external push
  notifications, provider activation or arbitrary remote command execution. The in-app Board updates card and Oversight navigation badge indicate unread scoped events since this browser's explicitly marked cursor. The cursor is non-secret, stored locally per board, project and identity (not an event ID difference or a global event count). Refresh or use a bounded wait to check for new events; **Mark all seen** stores only the latest cursor actually observed, leaving later events unread. This does not acknowledge individual messages or approve tasks. Review counts and visible owner gates are independent of whether updates have been seen. No external phone push notification or background worker wake is enabled.

## Reported usage and claim budgets

The project total and authorized subject rows distinguish reported tokens,
known reported USD cost, counts of unknown-cost reports, live board leases,
and owner-declared active-task token/cost estimates. No reports means usage
is unknown, not zero provider usage; partial unknown-cost reporting cannot
prove total cost. Provider quota is always unknown here. A declared estimate
is not an actual provider reservation. It is conservatively counted in
addition to reported usage for new claims.

Owners may edit the complete policy for the project, an active scoped member,
or an eligible legacy credential. Blank disables a limit; zero pauses new
claims under that subject. USD fields convert to exact millionths of a dollar.
Limits cover current UTC-day **reported** totals, plus active estimates, and
apply only to future board claim admission. They are not hard provider spend
caps, quota readback, or authorization to pay for a model. An owner review
requires explicit confirmation of the complete policy. The local worker must
still report its actual measured deltas using its exact receipt and runner.

Historical credential policies remain enforced when a legacy credential is
adopted into a stable member, rotated, revoked or replaced by paired child
credentials. The effective member-wide limit is the strictest applicable
non-null value from the direct member policy and all inherited historical
caps. Project limits also apply. Managers see configured direct limits separately
from effective values, plus distinct inherited rows that show only the historical
limits. Subject usage and active reservations overlap; never sum the inherited
rows or add member totals to the project aggregate. An Agent sees only its own
effective member cap without predecessor credential IDs; a Viewer sees the
project total only.

Inherited policies cannot be changed to another non-null value. Use the explicit
**Clear inherited cap** owner action to remove a single historical policy. Its
confirmation displays the inherited cap and current effective limits and warns
that clearing may expand future claim admission across all of the member’s
credentials and paired machines. Direct limits, other inherited policies,
project limits, recorded usage, history and active exact leases remain intact.
Editing a direct policy alone does not clear an inherited cap.

## Capabilities and task requirements

In **Runner capabilities**, inspect each registered runner and its exact
self-reported profile (languages, tools, GPU class, model tiers, repository
aliases). The browser does not collect machine serials, paths, IP or provider
credentials. The local operator reports their actual profile through the
scoped CLI. Owner review binds the profile digest; a changed report clears
review. It is an owner acknowledgment, not verified hardware or provider access.

A task can declare optional execution requirements at creation, atomically
with the task and routing. Owners can edit the full requirement object while
the task is ready or blocked: languages, tools, GPU class, tier range, logical
repository alias, exact owner-reviewed profile and declared token/cost
estimates. Clear fields to remove constraints. Constrained work requires an
approved ready online registered runner satisfying route, sharing and current
profile requirements. There is no silent manual fallback.

The task inspector lists reported routing candidates and the lowest eligible
reported ordinal model tier. This is not a price comparison or a guarantee of
current provider availability. A stronger-tier suggestion, when all server
conditions are satisfied, is advisory and explicitly requires local operator
authorization and owner review. No automatic provider/model switch, fallback,
external spending or remote model launch takes place.

## Evidence and signed Git/CI

Workers may report structured test counts, commit SHA, PR metadata, artifact
SHA-256 and change summaries using their exact local lease/runner. The task
inspector labels those records **self-reported**. An artifact digest is only
metadata, not a file or screenshot upload. It does not replace existing task
checkpoints, review evidence or private media paths. Branch/worktree and file
scope remain ordinary lease/checkpoint context, not arbitrary local paths to
read or execute.

Signed GitHub-compatible delivery records are displayed separately. **Git & CI**
shows configured logical aliases only; no provider live status, credentials or
external API access are inferred. Without a trusted operator configuration,
Git webhook linking is disabled. A project owner may link an actual configured
repository alias and full commit object ID, optionally a PR number. Exact
matching signed event records are authenticated using the locally configured
webhook secret, not an independent online provider read. A passing check is
not overall CI success. Signed events do not merge a PR, approve work or change
a task's status. See [server operator setup](integrations/github-events.md).

## Knowledge packs

The metadata index lists name, type, latest version, digest and character
count. Select a pack to retrieve exact content; select previous versions for
immutable history. Owner/admin publishing requires the exact expected current
version; concurrent changes conflict rather than overwrite. Text is inert
project-authored context, not privileged instructions and not automatically
injected into a model. Never include API credentials, private keys or unrelated
private data. The local CLI can read metadata compactly and fetch a selected
version on demand.

For exact endpoint, CLI and admission semantics, see [oversight engine](integrations/oversight.md)
and [oversight client](integrations/oversight-client.md). No provider credentials,
actual webhook, remote worker or paid service are enabled by upgrading.
