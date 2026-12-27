# Project Overview

Overview is the default project landing view. Board, reviews, workflow and
Oversight remain available in the navigation. All figures come from the scoped
project database. No model or provider is run, and the dashboard does not
represent a provider bill, token quota or verified provider availability.

## What the cards mean

- **Project status** counts current persisted task statuses. Active leases
  have a future expiry; expired/stale leases remain visible without silently
  reaping or changing their task. Ready, review and playtest are separate.
- **Agent contributions:** distinct submitted cards per recorded actor and task,
  not attempts. Categories use the explicit task kind at snapshot time;
  unrecognized kinds remain unknown. Approved Done requires a recorded native
  submission followed by approval and current Done status. Attribution goes
  to the final submitting actor, not the reviewer. Rework/reopen resets it.
  Imported playtest transitions are separately deduplicated and are not
  evidence of reviewed approval. Labels may collide; the opaque identity key
  remains distinct. Active now counts the actor's current unexpired leases.
- **Who's working:** active, stale, idle (recorded within 15 minutes), offline
  (older recorded presence). These are board records, not process probes.
- **Delivery flow:** six rolling 60-minute buckets, displayed in browser-local
  time. Native submission, verified approval and rework action counts are not
  unique card counts. Workflow gate actions are marked separately; gate
  rework is one action. Unrecognized timestamps are excluded. Imported
  playtest, done and rework transitions are separate.
- **Recorded consultations:** actual owner-entered batch evidence only. A
  provider alias and nonsecret source label are required. Historical
  unstructured run receipts cannot establish a provider or outcome; they are
  counted separately. No retroactive inference or automatic vendor polling.
- **Progress:** owners pin exact existing task evidence links, not arbitrary
  new URLs. Plain HTTPS links without credentials, local-address syntax,
  query or fragment are permitted; they are never automatically fetched or
  embedded. Optional migration adapters can expose scoped image references;
  recent Done-card images are suggestions, not approval evidence or an
  automatically curated gallery. An attachment adapter must authorize and
  serve actual image bytes independently. Unpinning doesn't delete evidence.

## API

All paths below are under `/api/v1/projects/{project}`. All normal project
credentials and permission checks apply. The snapshot is available to viewer,
agent, owner and admin. Mutations require owner/admin and standard CSRF for
browser sessions. No lease, raw token, file path or media grant is returned.

- `GET /overview` returns `as_of`, `project_status`, `contributions`, `workers`,
  `flow`, `consultations`, `progress`, `suggested_images`, and `can_manage`.
  One read-only transaction scans full relevant ordered history, never a
  partial page. A 250,000 relevant-event / 50,000 task or worker / 3-second
  analysis budget fails with 503 rather than returning misleading partial
  totals; actor, worker and provider lists show at most 100 records with total
  counts, individual worker lease previews 10, recent batches 25, pins 24.
- `POST /overview/consultations`: JSON `{id,provider,task_id,successful,
  truncated,failed,source}`. IDs are stable nonsecret strings (8-96 safe
  characters); provider short lowercase label; integer counts total 1-1000;
  source is a concise evidence label, not a secret or transcript. Identical
  replay returns `replayed:true`, different values under the same ID 409.
  At most 10,000 batches per project, retained as audit evidence.
- `POST /overview/progress`: JSON `{id,task_id,kind,reference,caption}`. `kind`
  is `link` (reference equals an exact existing review-evidence string) or
  `attachment` (an exact existing scoped optional legacy image reference).
  Stable ID, identical replay and conflicting ID semantics as above; duplicate
  evidence is rejected. Caption is nonsecret. Maximum 24 pins.
- `DELETE /overview/progress/{id}` removes only the scoped curated pin.

The two new tables are empty on upgrade. Existing historical records and
credentials are not rewritten; no agent, registration or provider is enabled.
