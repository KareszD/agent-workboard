# Workboard workflow engine — staged integration contract

Status: workflow engine integrated into the separate v0.4 candidate from the
exact frozen v0.3 member-control release. The v0.3 authenticated identity,
paired runner, requester, private sharing and lease fences remain mandatory.
This is not a production deployment and does not by itself launch models,
activate runners, send external notifications, or connect ChatGPT Dots.

## Model

A template is an immutable, versioned, bounded directed acyclic graph (DAG).
A run freezes the exact template version/digest and creates one ordinary
Workboard task per node atomically. Every work task uses existing holds,
dependency readiness, file reservations, runner routing, lease receipts,
checkpoint/submit and owner review. The board remains authoritative; T3 and
other local clients remain opt-in execution layers.

- 2–32 steps, at most 256 dependency/independence references, 256 KiB normalized
  definition, 100 custom templates/project, 100 versions/template and 1,000
  durable workflow runs/project. A unique final sink must be an owner gate.
- Roles: work, implement, test, critic, fix, gate. A critic names at least one
  upstream work step in independent_from. Other work roles may also specify
  independence. References must be transitive prerequisites.
- Credential independence is enforced on *all* old/new claim routes and
  read-only next/context/wait selection against any execution credential that
  previously claimed/submitted the referenced upstream step, including prior
  attempts. No claim may go to the same worker credential. This does not prove
  different providers, models, physical machines or humans. Distinct delegated
  runner credentials owned by one member may be independent executors.
- Owner/admin review cannot approve their own workflow submission. After the
  v0.3 member foundation, two human credentials with the same stable member id
  are considered the same human; the human owner may review their own child
  runner's output. Legacy identity is credential-only. All work-step review
  requests must include expected_attempt and expected_submission_id from the
  workflow task metadata. A delayed request cannot approve a later submission.
  Ordinary (non-workflow) review API is unchanged. Normal work-step rework
  increments its attempt while the workflow-gate rework increments affected descendants. Final gates also require
  a reviewer separate from upstream execution identities. The current module
  snapshots credential id/member id/kind at fenced claim/submit, never secrets.
- Gate tasks are permanently unclaimable (owner hold + workflow guard); only
  the owner-decision endpoint can close them, after approved prerequisites.
  There is no automatic approval, automatic repair, model call, shell or code
  execution. Existing ordinary non-workflow task semantics are unchanged.
- Manual hold prevents new claims, never revokes existing leases. A worker
  with a current exact receipt may heartbeat, checkpoint, finish and submit.
  Releasing admission wakes the existing deterministic agent wait.
- A rework decision is intentional: select an upstream work step, give a
  reason and provide the current gate attempt. The chosen task and every
  downstream descendant reopen atomically, each gets a new attempt, and old
  current approval evidence is cleared. Previous submitted/approved evidence,
  actor history, checkpoints and event records remain. Refuse rework if it
  would reset active or submitted work or invalidate any external task
  dependency. Completed runs cannot be reopened; create a new run.
- Each work-step dependency, feature/run identity and kind cannot be changed
  via the ordinary task edit endpoint. Gate hold/state, worker configuration
  and routing cannot be changed there or through the dedicated task-routing
  endpoint. Owners can still edit normal work-task descriptions, priorities,
  reservations and routing; current edits may appear alongside the immutable
  step description. Every generated task inherits the exact authenticated
  workflow requester's member identity (or remains legacy-unattributed).
  Individual workflow nodes cannot adopt a different requester to bypass
  personal machine sharing.
- Project routing is inherited by default. A template step may explicitly use
  inherit/manual/mixed/any. Pinning is deliberately a separate per-task
  owner action against an actual approved runner, not a stale named computer
  hidden in a reusable template.

## REST contract

All paths below are under /api/v1/projects/{project}/workflows and obey the
existing browser CSRF, bearer authentication, per-project scope and maintenance
fence. Scoped viewers and agents may read; owner/admin alone publish, preview,
instantiate, hold/resume and decide. An agent cannot manufacture owner gates.
Workflow reads and dry-run preview use a true query-only SQLite transaction;
no changes to presence, expiry, task sequences, event rows or request fences.

| Method | Path | Fields/result |
|--|--|--|
| GET | /templates | Latest versions, compact metadata + step count. Built-in quality-pipeline v1 is always available, requires no seed writes. |
| GET | /templates/{id}?version=1 | Full immutable definition with digest. Omit version for latest. |
| GET | /templates/{id}/versions | All version numbers/digests/creation times. |
| POST | /templates | Publish explicit next version, starting at 1. Same exact version+digest returns replayed=true; conflicting content 409. |
| POST | /preview | template_id, explicit version, optional title/brief. Returns graph + task drafts; never writes/claims/launches. |
| POST | /runs | Same as preview plus stable run_key. Atomic expansion. Same human member (legacy exact credential)/project/run_key and exact normalized request returns same run even after member token rotation or explicit adoption of the original legacy human credential; mismatch 409. Store key digest only. Optional template_digest from preview (recommended) guards against mismatched code/built-in versions. |
| GET | /runs?limit=30&offset=0 | Paginated compact run status; no evidence payload. |
| GET | /runs/{run_id} | Current run steps, task ids, dependency/hold/route/claim state, original/current title/description, attempt and review evidence. |
| PATCH | /runs/{run_id}/hold | {hold:true,reason:"..."} or false; same state no-op. |
| POST | /runs/{run_id}/steps/{key}/decision | {decision:"approve",expected_attempt:1,note:"..."} or decision="rework" plus rework_step="upstream-key". |

Historical execution identity is immutable. Explicit adoption and later token
rotation cannot manufacture an independent reviewer: the durable human grant
links previously unmapped execution to the same member, even after the
original credential is revoked. Distinct paired child runner credentials
remain independent execution identities. Public gate evidence uses the stable
member ID for a mapped human; the gate audit event preserves the exact
credential used for the decision.

Example builder payload:
```json
{
  "id": "delivery",
  "version": 1,
  "title": "Quality delivery",
  "description": "Two independent branches and a gate",
  "steps": [
    {"key":"build","role":"implement","title":"Build","touches":["src"],"priority":"P1"},
    {"key":"test","role":"test","title":"Test","depends_on":["build"],"independent_from":["build"]},
    {"key":"critic","role":"critic","title":"Critique","depends_on":["build"],"independent_from":["build"]},
    {"key":"fix","role":"fix","title":"Fix decisions","depends_on":["test","critic"]},
    {"key":"approve","role":"gate","title":"Owner review","depends_on":["fix"]}
  ]
}
```

Step description, model_hint and touches are inert bounded metadata. Model hint
does not select a provider or guarantee quality. A run's optional brief is
copied into each task description as text, never parsed as executable instructions
by the server. No interpolation or arbitrary condition language.

State is derived from the exact current tasks, not optimistic labels:
completed (all done), held, running, awaiting_owner (submitted work or ready
gate), ready, blocked. The run step state distinguishes waiting_dependencies,
awaiting_owner, held, blocked and task statuses. Expired leases project as ready
for reads; only actual existing mutations reap. `state=ready` means generic
structural/routing readiness; step can_claim/claim_blocked_by are evaluated for
the requesting credential without implicitly selecting another runner.
The run step and task workflow metadata expose authoritative can_approve and
can_rework for the current caller and exact current work submission. Gate
can_decide uses the workflow owner-decision endpoint, whereas work-step review
uses the ordinary task review endpoint with its current proof. The server
rechecks every decision transactionally. The response contains no lease
receipts or access secrets. For work steps in
review/playtest, use the exact workflow attempt and submission id from GET task
(or GET run step) for existing task review actions. Example POST
/tasks/T-7/approve: {note:"verified",expected_attempt:1,expected_submission_id:12}.
The numbers refer to the current durable submission, not the task id. Work-step
rework uses the same proof plus a nonempty note. A generic approval button that
does not show or submit these fields must not be used for workflow cards.

## Integration into v0.3 member architecture and v0.4 release

This module's domain.py and http.py delta intentionally contains only narrow
hooks. Do not copy entire files over the later v0.3 versions; rebase the small
patch and independently review exact merge locations:

1. Board.__init__ executes WORKFLOW_SCHEMA after existing schema (four empty
   additive tables, indexes, no old rows rewritten). Import .workflows lazily
   to avoid circular import. Project and task references are scoped foreign keys.
2. Board._route_context adds claim_context; _route_view generic blocked reason,
   _route_claim_error per-credential reason (used by direct and next/compact
   claims and all agent selection). _task_view adds workflow metadata only to
   workflow tasks. Recheck all new claim routes introduced by v0.3/v0.4.
3. _claim and _lease_action submit call record_actor within exact existing
   transaction. _review calls before_task_review with body (requires exact
   workflow attempt and submission id; checks self-review and preserves ordinary
   approval payload), and after_task_rework increments the current work attempt.
   _edit_task validates frozen
   graph fields. Never bypass these guards from the MCP connector or a new UI.
   Valid active lease replay remains active after workflow hold and no new
   durable idempotency slot or extra actor row is created.
4. _dispatch calls handle under existing transaction for workflows mutation;
   Board.dispatch handles GET workflows and POST preview in a query-only
   snapshot. In http.py, skip HTTP receipt allocation for preview while
   preserving stable run-level key inside the run transaction. HTTP has normal
   role/project authorization. New member identity contract:
   principal.member_id and principal.credential_kind (human|runner). Ensure
   launcher/MCP identities cannot forge these values; they come from auth.
5. Existing public generic event log contains workflow_template_published,
   workflow_started, workflow_held/resumed, workflow_step_reopened,
   workflow_gate_rework/approved. Existing task events contain claim/submit,
   evidence and review. Long-poll wake uses existing project cursor and
   condition notification with durable replay fallback. All changes remain in
   ordinary transaction, no separate external event service.
6. Existing immutable updater must test actual previous live schema → additive
   new tables and reverse rollback preserving all old data/session/media.
   Runtime archive includes board/workflows.py under existing board/*.py
   whitelist. No provider/runner/profile activation during update.
7. UI owner builder needs version list, preview, stable saved local run_key,
   DAG visual nodes/edges, explicit submit for approval, gate decision attempt,
   show the exact work-step review proof from workflow metadata, confirm rework
   affected nodes, hold/resume and exact status. Render all
   user-provided titles/briefs/evidence as text. No frontend-only permission,
   no fake progress or remote model launch. Connection/routing choices remain
   existing v0.2.5/v0.3 settings.

## Next-phase structured collaboration and event wake (design, not implemented)

Use typed per-task records referencing known project membership and optional
specific task/run/step. Extend comments with structured record type rather than
overload task status or lease; project-scoped IDs and durable event log, pagination,
sender identity from auth, no raw bearer/lease/provider secrets in messages.
Suggested types:

- discussion (body, optional @member ids validated in current project)
- handoff (task id, source identity, target optional member/runner, current
  checkpoint/commit, changed files, next action, blocker, evidence references);
  posting a handoff does not transfer a lease; explicit release/claim still
  required, with exact current runner/receipt and project scope.
- escalation (task id, category/priority, reason and requested decision);
  does not approve, reassign or run a stronger model automatically.
- acknowledgment (record id, actor, time) durable, optional advisory.

Each write emits a compact event containing scoped record id/type/task id,
not full task text/secrets, in one DB transaction. Consumers resume from a
known durable event cursor with bounded list, and can wait through existing
read-only agent wait (10-second bounded, no model polling). Add a generic scoped
events/wait endpoint only after review for non-agent viewer/owner consumers;
filter before scheduling delivery, enforce per-client wait capacity and
revalidate revoked auth while waiting. Optional external webhooks/event adapters
need per-project opt-in, authenticated delivery, replay idempotency, bounded
retry/backoff, allowlisted endpoint and no payload secrets. Never assume
ChatGPT Dot custom MCP/event wake is available for an account; MCP clients
may explicitly read/act using ordinary scoped tools and pull fallback.
Adapter integration is separate from auto-start permissions or provider usage.

Visual workflows and structured communication are foundation for supervisor,
budgets/usage, evidence, project knowledge and model escalation roadmap phases.
Budget enforcement must distinguish admission limits from self-reported usage;
no fake cost/provider facts. No outbound notification or model calls in this
engine.
