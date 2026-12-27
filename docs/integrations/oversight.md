# Oversight prototype: capability routing, recorded budgets, evidence and knowledge

This additive backend originated on v0.2.5 and has been integrated with the v0.4.0 member and workflow foundation. It adds six empty tables without
rewriting existing tasks, sessions, tokens, leases, routing or media. It is
not an activated provider integration or a billing system. No external URL,
repository, host or provider is accessed.

## Endpoint contract

All paths below start with `/api/v1/projects/{project}/oversight`.
Project scope, existing credential roles, maintenance gates and CSRF apply.
GETs are query-only and don't reap leases or refresh workers.

| Method and suffix | Permission and effect |
| --- | --- |
| PATCH /capabilities/{runner_id} | Exact scoped agent bearer owning registered runner; self-report full profile |
| GET /capabilities/{runner_id} | Scoped read; no host paths, IP or keys |
| PATCH /capabilities/{runner_id}/review | Owner/admin; supply exact `expected_digest` and `reviewed` bool; report change invalidates review |
| PATCH /requirements/{task_id} | Owner/admin only, ready/blocked tasks |
| GET /requirements/{task_id} | Scoped read; requirements and advisory capability candidates |
| PATCH /policy | Owner/admin; replace project-level claim limits |
| PATCH /policy/{subject_id} | Owner/admin; replace scoped credential or member limits |
| GET /policy | Project aggregate; own agent subject; owner/admin all relevant subjects |
| POST /usage/{task_id} | Exact active lease and runner receipt with bearer; incremental report |
| GET /summary | Scoped read-only supervisor snapshot |
| POST /evidence/{task_id} | Exact active lease and runner receipt; structured evidence |
| GET /evidence/{task_id} | Scoped evidence listing, no receipt |
| GET /knowledge | Metadata only, current versions |
| GET /knowledge/{name}[/version] | Specific content on demand |
| POST /knowledge/{name} | Owner/admin only; immutable next version, expected version required |

A capability report example:

```json
{"languages":["python"],"tools":["git","pytest"],"gpu_class":"discrete","model_tiers":["basic","standard"],"repositories":["demo"]}
```

All fields are bounded enums or short aliases. GPU and model categories are
self-reported, not detected. The owner review records the exact profile
digest and is NOT hardware or provider verification. Requirements may include
`languages`, `tools`, `min_gpu`, `min_tier`, `max_tier`, `repository`,
`owner_reviewed`, `reserve_tokens` and `reserve_usd_micros`. Empty/zero
values leave the old admission behavior intact. For atomic task creation an
owner/admin may pass `requirements` within the existing task create body.
A capability constraint requires an approved, online, ready registered
runner that actually reports all required fields; manual work is not an
implicit fallback for a constrained task. Existing pinned/mixed/any/manual
rules remain hard gates.

The advisory candidate list honors route mode, availability, requested
capabilities, member-sharing admission, independent workflow credential checks, held/gate
stages, and claim budgets. The lowest eligible *reported* tier is a recommendation, not a
model override, provider launch, price estimate, or guarantee that the
task can acquire its other dependency/lock/workflow gates. A local operator
must configure and authorize the actual provider/models. No fallback to a
stronger or costly provider is performed.

## Budget semantics

Policy example (all fields independently optional, null disables; zero
pauses new claims):

```json
{"max_active":2,"daily_reported_tokens":500000,"daily_reported_usd_micros":2000000}
```

Usage reports contain incremental deltas, not cumulative snapshots:
`report_id` (nonsecret unique stable lower-case label), exact existing
`lease_id`, `runner_id` when lease bound, provider enum, model-tier enum,
input/output token deltas and optional reported USD micros. Missing cost
is explicitly counted as unknown. Report ids are immutable per project and
credential; exact replay does not add usage or history, even after the
lease ends, and mismatched replay fails. A new report needs the currently
valid exact task/runner fence. Revocation still denies auth.

Limits use today's UTC **reported** totals plus optional, conservatively
held, owner-declared task estimates for currently live leases. Actual
reported usage and a remaining active estimate are counted separately
(conservative double-counting, not an actual provider reservation).
The next claim is serialized and checked against project + authenticated
subject + any prior credential-specific limit, including its own declared
reservation. Once the lease ends, its estimate is released. Limits do not
retroactively revoke existing claims, stop providers, block reporting or
prevent finishing/reviewing work. Expiration and UTC midnight are observed
without mutating GET endpoints. A person may continue using a provider
outside the board. There is NO provider quota readback, trusted cost
measurement, hard provider spend cap or automatic spending. Unknown actual
costs may exceed a reported limit; UI must label that truthfully.

Legacy credentials are separate subjects, not inferred people. The staged
resolver recognizes the v0.3 auth_credential_grants schema, maps child
credentials via persisted stable member id, and aggregates the member's
active leases and reported usage. Legacy human credential limits become additional member-wide limits after
explicit adoption, using exact historical grants in the same project even
if the old credential is revoked. New human credentials and paired children
inherit the same caps and member-wide usage/active-task estimates; the most
restrictive limit wins (not a sum or reset). Managers can explicitly clear a
predecessor policy, including after revocation, after deciding how to
configure member limits. Nonmanager policy views use stable member aggregate
and effective intersections without predecessor IDs. Manager rows may
repeat the same member totals for inherited-policy provenance; never sum
subject rows. Historic ledger rows never change. The integrated tests use actual authenticated legacy adoption, replacement
credentials, paired siblings and parent revocation; no fabricated grant rows.

## Health, evidence and knowledge

The health read projects expired leases without rewriting tasks; shows
stale/quiet active/blocked/approval counts and bounded task samples, and
repeated rework/expiry signals from committed events. A quiet task is merely
a signal, not proof the agent is stuck. No lease is ever revoked by health.
Existing dependency/path-lock blockers are reused. Existing runner heartbeats
remain the authoritative observed availability source.

Evidence types: test counts with short human summary; full commit SHA with
repository alias; PR number/status with alias; artifact SHA-256 + media
type + summary (no binary upload or path); and short change summary.
All are marked self-reported. A real screenshot upload remains the existing
runner-bound private evidence path. A PR state claim or commit digest here
does not prove CI passed. No URLs/paths are fetched or accepted in this
schema. A future authenticated GitHub event adapter should record its own
origin and exact run/commit metadata, not upgrade an agent claim to verified CI.

Knowledge packs are versioned, bounded project-authored text: architecture,
standards, skill or context. GET index is metadata only; fetch a specific
pack/version explicitly. Treat text as untrusted project data, not privileged
instructions. Don't store credentials, private keys or raw logs; common
credential-shaped strings, including concatenated prefixes, and exact currently
stored lease receipts in visible metadata are rejected. Historical imported
visible content is redacted on read without rewriting audit rows. Arbitrary
free text may still contain unknown secrets, so owner review matters.

## Integration and release acceptance checklist

- Additive schema and minimal domain/http hooks are integrated against
  v0.4.0. Preserve this minimal merge when advancing the release base.
- Add oversight schema at initialization; preserve old table rows/indexes
  and auth/member/session migration. Use the existing authenticated member
  transaction revalidation for all oversight reads/writes; no old token or
  child may bypass a newer revoke rule. Keep root/admin authorization and
  member ownership/sharing checks intact.
- Add context to route context; apply oversight.claim_error only AFTER
  existing route, sharing and workflow/independent-critic constraints.
  All direct, next, compact and historical replay paths must keep their
  existing lease/idempotency checks. A historical active replay is not a
  new claim. Add UTC day to existing read-only wait marker.
- Add task requirements in the create transaction; preserve existing
  workflow/requester associations. Existing ready tasks without requirements
  or budget policies remain unchanged. Preserve current lease finish,
  heartbeat, submit, review and release behavior.
- Add new prefix dispatcher with read-only GET and atomic mutations, and
  bearer-only local reporting guard in existing HTTP auth. Do not fork
  maintenance/CSRF logic or allow cross-origin local reporting.
- Before a release, rerun actual v0.3 member/child revocation, .4 workflow
  gate and concurrent reservation tests and full integrated UI + managed
  immutable updater migration/rollback. Private gateway must keep public
  auth and media admission/fence behavior. Do not deploy this worktree.
- UI and hosted/private gateway acceptance remain separate staged tasks.
  No invented provider quota; label reports and reservations.
- Git integration remains separate: operator-enabled authenticated webhook
  exact repository/project mapping, HMAC over original bounded body,
  replay-safe normalized check/PR metadata and full commit/run identity.
  No external fetch or auto-approval. Show verified delivery vs runner
  reports separately; GitHub credentials/real delivery setup is opt-in.
