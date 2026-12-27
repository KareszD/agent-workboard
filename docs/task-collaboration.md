# Structured task conversations and compact event wake

Status: staged implementation on the isolated workflow engine branch, intended
for the v0.4 agent collaboration release after the v0.3 member/runner foundation.
No production deployment, external notification or provider activation.

## Authority and visibility

Task conversations are project-visible, not private direct messages. Every
authorized reader in that project may read the records. Mentions are exact
metadata for in-app/agent-side filtering, **not** notification, authorization,
lease transfer, approval, routing, machine access, or a request to execute
arbitrary commands. No server-side model, T3/other provider, shell or external
callback is invoked.

- Scoped owner/admin/agent may post. Viewers read only. Owner/admin alone post
  the advisory decision type. Existing browser origin/CSRF/current-identity
  checks remain mandatory for browser mutations; bearer credentials remain
  scoped. Current authority is revalidated in the same read/write transaction.
- Stable active member IDs are preferred for v0.3 humans. A registered runner
  ID resolves its exact scoped active child credential internally (including
  current member and parent grant); offline or paused admission does not prevent
  receiving an advisory mention. Revoked actors, other projects and unknown
  IDs fail uniformly. Known legacy scoped credential IDs are discoverable only
  after visible project worker/event/runner participation. Directory excludes
  unrelated global admin credential IDs, unmapped unknown tokens and duplicate
  human/child credential details. Mapped human/child token IDs and registered legacy runner token IDs are
  not mention aliases; use their public member/runner IDs. Human token rotation
  should use stable member mentions.
- The author is derived from authentication, never body text. The database
  retains exact credential id/member id/kind/role and a safe display label;
  public author id uses member id for humans, registered runner id for paired
  execution, or known unregistered scoped legacy id. An unregistered paired child or
  legacy global admin has no project mention id; the existing audit still knows the exact internal actor. No
  raw bearer, digest, member parent credential, machine label, machine path,
  IP, pairing secret or provider configuration is taken from auth metadata.
  Runner author labels are generic. Human/member names are project-visible
  sanitized labels.
- Known board bearer/session/pairing/lease shapes and common external credential
  patterns are rejected from message text. This is a conservative safety guard,
  not proof that arbitrary prose is secret-free. Never paste passwords,
  financial details, unrelated private data, local absolute paths or provider
  secrets. Typed file references are bounded logical repository-relative names;
  the board does not read or execute them.

## REST contract

Under /api/v1/projects/{project}:

| Method | Path | Purpose |
|--|--|--|
| GET | /chat/actors?after=&limit=50 | Minimal active scoped actor directory, cursor over examined ids. Filtered pages may be empty yet has_more=true; use next_after. |
| GET | /tasks/{task}/messages?limit=50 | Latest bounded page in ascending order; use next_before for older history. |
| GET | /tasks/{task}/messages?before={cursor}&limit=50 | Older page; exclusive cursor. |
| GET | /tasks/{task}/messages?after={cursor}&limit=50 | Newer page; exclusive cursor (after=0 for complete chronological replay). |
| GET | /tasks/{task}/messages/{message_id} | Exact same-project/same-task message. |
| POST | /tasks/{task}/messages | Create an immutable structured message + one durable event in a single transaction. |
| GET | /events/feed?since=0&limit=50 | Compact durable event page in ascending cursor order, no raw details/body/actor metadata. |
| GET | /events/wait?since={cursor}&timeout=10&limit=50 | Deterministic bounded wait; returns events, timeout or draining. |

Messages use stable client-generated message_key (8–96 safe ASCII characters).
A digest of normalized content and key is unique per project/actor; mapped
human actors are scoped to their stable member id, so rotating their human
credential does not accidentally duplicate a posted record. Explicit adoption
of an originally legacy human credential reconciles the historical key scope
as well, including after revocation; distinct members and paired children
remain separate. Public views resolve adopted historical author/mention/target
identifiers to the stable human member ID without modifying the stored audit
or normalized request digest. Reusing the same key with
exact normalized content returns the historical message, replayed=true, with no
extra event. A different body/type/task/proof under the same key returns 409.
No generic request-fence tombstone is created for message posts: this receipt
is atomic with the message itself. An optional ordinary Idempotency-Key header
does not replace the required message_key. Existing task/claim fences remain.

Examples (illustrative ids only):

```json
{
  "type": "discussion",
  "message_key": "client-note-123",
  "body": "The input validation is ready for independent review.",
  "mentions": ["member_0123456789abcdef0123456789abcdef"],
  "data": {}
}
```

```json
{
  "type": "handoff",
  "message_key": "client-handoff-123",
  "body": "Evidence is attached to the task.",
  "lease_id": "<exact current lease receipt supplied locally>",
  "runner_id": "<exact registered runner for a bound lease>",
  "data": {
    "progress": "Parser implementation and tests completed.",
    "files": ["src/parser.py", "tests/test_parser.py"],
    "commit_sha": "abcdef1",
    "next_action": "Independently verify parser edge cases.",
    "blocker": "",
    "target": "runner_0123456789abcdef0123456789abcdef"
  }
}
```

Only handoff accepts lease_id and runner_id. It must match the current
unexpired credential/task/runner fence. For an unbound legacy lease omit
runner_id. Sending a handoff never renews, checkpoints, revokes, releases,
transfers or approves the lease; use existing exact receipt actions separately.
The receipt and runner proof are used only for validation and one-way
idempotency fingerprint, never persisted as message data or returned. Exact
historical replay after that lease ends simply returns the original record;
a new handoff under an ended or mismatched lease is rejected. Workflow messages
capture original run id/step key/role/attempt at posting, so history remains
attached to the actual attempt after a rework.

Other structured data:

- escalation: nonempty body and requested_decision, category
  blocker/review/resources/policy/other, priority P0–P3, optional same-task
  reference_id. A priority is an advisory signal, not automatic model
  escalation, execution, or routing.
- decision: owner/admin nonempty body, disposition recorded/recommend/defer/
  decline and optional same-task reference_id. This is **not** an actual
  approval or task-state change. Use existing workflow owner-gate decision or
  task review with the exact current submission proof for actual decisions.
- ack: exact same-task reference_id, optional body, no new mentions. This is
  an acknowledgment record, not consent to an external action or review.
- discussion: nonempty body, data={}; optional mentions.

Bounds: 8,000 characters free-form body; handoff progress 4,000, next action/
blocker/requested decision 2,000; maximum 16 distinct mentions, 32 relative
file paths; total normalized body/mentions/data ≤32 KiB. 100,000 stored messages
per project and 10,000 per active author scope, with no silent trimming or
rewriting. Read pages max100. All structured data keys are allowlisted;
unexpected fields are rejected, and free text is inert untrusted content.

## Durable feed and deterministic wake

Each committed message creates exactly one existing workboard_events row
task_message_posted with task/message id/type pointer only, plus the immutable
message row. No model or notification service is called. Cursor consumers save
**next_cursor** after processing a page, not latest_cursor (which may be ahead
when has_more=true). Read events with since=0 to bootstrap chronological history;
replay the same cursor safely, de-duplicate by event id, and drain pages while
has_more. The feed includes ordinary task/workflow/message events and a bounded
known event type set. Unknown later types appear as other rather than leaking
arbitrary imported event text. Task-scoped workflow events may include a
workflow_run_id, and task-message events include exact message id/type. No
raw details, chat text, author/credential ids, machine info or provider data in
compact feed. Resolve an event via the ordinary scoped task/message/workflow
read endpoints only if your deterministic client needs it.

After catching up, use GET /events/wait?since={saved cursor}&timeout=10. A local
runner/consumer can check event references against its own active member/runner
identity and only present substantive work to a model if the operator has
opted in. Other project changes do not return other-project content or cause
early "events" completion. Empty timeout does not consume model calls, create
worker presence/event rows, replay receipts, lease mutations or polling tokens.
The board remains plain task/message storage; consumer policy/agent execution
is outside this module.

The canonical GET wait reuses existing condition notification after successful
transactions and durable cursor fallback across restart. It shares the existing
agent wait capacity (8 globally, 1 per credential across both endpoints); scoped
owner/admin/agent/viewer can wait. Validate since/limit/timeout before allocating
the slot. Current authority, project scope, revocation and maintenance are
rechecked at least every second as well as immediate change notifications. A
short query-only SQLite snapshot and update-gate acquisition closes before
sleep. No long-held database transactions or update locks. Quiesce/freeze
rejects with 503; drain returns outcome=draining promptly and must not wake a
provider. The stock wait endpoint accepts only exact canonical raw GET route
(no trailing slash or percent-encoded aliases).

## v0.3/v0.4 integration handoff

The isolated follow-on commit contains only board/collaboration.py,
the small domain.py and http.py hooks, this documentation and synthetic tests.
Rebase/cherry-pick the narrow delta, not whole files, over actual v0.3 member
work and workflow engine. Verify:

1. Board initialization executes CHAT_SCHEMA after previous workflow schema,
   one additive empty table/index, preserving all prior schema/rows. Message
   rows use scoped task foreign keys and exact event references. Use immutable
   updater actual previous release → candidate + rollback rehearsal (including
   current member/session/runner tables and private media), not merely schema
   declaration. The independent module tests prove disposable prior workflow
   schema migration plus SQLite backup rollback; the release-stage managed
   supervisor must rerun the full exact artifact.
2. Board.dispatch early message read uses query_only and current principal
   grant revalidation (v0.3 Board._fresh_member_principal); message post uses
   its own small transaction and never calls _expire/_touch_worker. Exact
   handoff uses existing _assert_lease and _assert_runner_claim; preserve all
   v0.3 member scope/requester/sharing/runner checks. Normal task/Workflow
   claim, decisions and update admission stay distinct.
3. HTTP generic scoped authorization/CSRF remains. Skip generic request-fence
   creation only for exact POST task messages (atomic message_key). Compact
   GET event feed uses query-only snapshot; canonical GET event wait enters
   dedicated bounded handler; same shared wait cap. Current auth and scope
   rechecked. Successful message signals existing condition. Invalid methods,
   encoded/trailing wait aliases never enter sleeping handler.
4. **Private gateway integration is required**: its serialization/media lock
   must not cover the new exact canonical query-only GET /events/wait during
   sleep. Add only the reviewed version, healthy committed stock/no frozen
   markers, exact project/path, GET, same scope/CSRF behavior, bounded timeout
   and capacity as safe wait bypass. Reject aliases, non-GET and unrelated
   scope. All message mutations and artifact/media commits stay serialized
   behind current lock. Re-run independent gateway concurrency and historical
   media/OneBlock/archive protections before private release. Do not blanket
   bypass locks for the events or messages namespace.
5. The member API auth tables are queried only to validate scoped active
   member/runner pointers. On v0.3, call Auth.principal_for_row to revalidate
   active parent/member grants. No child token aliases or hidden parent ids
   become directory records. If grants exist but required resolver is absent,
   fail closed. Legacy v0.2.5 tests use active exact scoped credentials.
6. Visual task inspector/chat should show immutable author, timestamp, type,
   explicit workflow attempt, target/mentions and safe typed fields. Render
   free text/evidence as text (not HTML/markdown execution), show advisory
   decision label, explicit copy message reference and acknowledgment. UI must
   not imply "handoff sent" transfers work or "decision" approves a card.
   Owner workflow/task review actions explicitly separate.
7. For future MCP/plugin tools, expose narrow scoped reads/explicit message
   posts only, no unbounded model polling, no arbitrary code/URL, no token
   surface, no external notification without separate opt-in. Actual custom
   MCP/event support for each ChatGPT Dot account remains unverified. A
   compatible tool may explicitly poll/read the feed and post messages; do not
   claim automatic Dot wake or send outward. Future adapter must enforce
   same role/scope/fences and idempotency, with explicit account permission.

No actual member, machine, runner, Dot, provider, credential, or production
task has been activated by this work.
