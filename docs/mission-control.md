# Mission control

Open **Overview → Follow agents** or **Mission control** in the project sidebar. A viewer can follow agents without editing the board. Click a task to inspect its evidence and owner review. The board does not start a provider, purchase credits, wake a model, read files, or ask agents to narrate anything.

## What you can see

- **Board actions:** claims, checkpoints, submissions, decisions, structured evidence, actual Git deliveries, and task-message pointers. Message/prompt bodies, logs and file contents are not streamed. Test evidence is a worker's report, not independent proof.
- **Agent signals:** up to the 50 most recently seen workers, showing up to eight held/expired leases each. The recorded runner heartbeat is separate. Neither an unexpired lease nor a recent heartbeat proves a tool or model is currently executing. Idle/offline refer only to board contact.
- **Hook activity** is optional. No hook means no granular action data. Actions are enums and counts, not a reconstruction of private reasoning.
- **Flow & usage:** rolling 24-hour completed *attempts*, not lifetime unique cards. Work time pairs an observed valid claim with a matching submission; review time pairs its submission with a decision. The sample size is shown. Returns and gate decisions are distinct; legacy/imported actions are not counted as verified native attempts. Queue counts are current stored statuses, not guaranteed eligibility; age is shown only when the transition is attributable.
- Token totals and partial USD costs come solely from fenced incremental usage reports. Unknown stays unknown, and a reported price of zero is not a missing price. Coverage means matched reports during observed submitted attempts, not complete coverage of all providers or the billing account. No default, assumed or scraped model price. Provider/tier are reported categories.
- **Filter & inspect:** filters act on the loaded page, newest action first. Load earlier pauses live updates to keep a stable timeline; view up to four additional pages, then resume to jump to now. Details stay project-scoped. Switching tabs suspends the network wait but preserves your manual pause, filters and loaded history in that same signed-in project. Returning to a live view resumes automatically. A disconnected page retains its last timestamp; signing out or switching projects clears its data.

## Add a hook without adding a model call

Use a scoped worker token in its private protected environment, an existing active lease in `BOARD_LEASE`, and the same global `--runner-state FILE` for a registered runner. Do not copy these settings into a prompt, report, URL, or Git repository. The CLI works standalone with the normal token/project/base flags.

After the local build/test tool produces an actual result, coalesce one small batch and generate a nonsecret lowercase UUIDv4 locally. Reuse that same ID when retrying the same batch. Example (replace the illustrative count with the actual runner count):

```sh
python boardctl.py oversight execution-report T-42 \
  --report-id 3bdc4221-34bb-4a05-ac4b-5ca519a8dccb \
  --step build finished 1 --step test passed 17
```

Only `action`, `outcome`, and integer `count` per step. Actions: inspect, edit, build, test, commit, review, render, package, workflow. Outcomes: started, finished, passed, failed, blocked, skipped, completed, cancelled, stopped. A workflow completion is not a test pass or owner approval. Do not report every token, character, or tool invocation. No free-text fields. Individual commits/artifacts/tests can use the existing `oversight evidence-report`; actual token counts and any reported price go through `oversight usage-report`. An event from that endpoint is not proof of vendor billing.

For a **previously configured and explicitly authorized** T3 run/resume, add `--report-terminal` to report only the observed terminal workflow state. It is off by default; it doesn't enable provider execution, register a runner, or reveal steps, prompts, output or costs. Failure of an optional telemetry delivery cannot block the normal fenced result/review handoff. Other adapters can use the same local CLI after approved actions. No hosted integrations are silently enabled.

**Wire format:** authenticated `POST /api/v1/projects/{project}/oversight/execution/{task}` body `{report_id,lease_id,runner_id?,steps:[{action,outcome,count}]}`. The worker token, project, task, and exact active runner/lease fence match atomically; duplicate identical receipts replay, changed content conflicts. Viewer/browser sessions cannot submit execution counters. New batches accept 1–12 distinct counters, 1–1000 each, at most one batch per 5 seconds and 512 per rolling day per reporter; project cap 8192 retained batches. A 429 means back off and aggregate locally, **not** make a model call. No automatic retries under a new ID.

**Retention:** granular reports are visible for seven days and old rows are physically pruned on the next accepted write in the same project. An inactive project can retain expired rows on disk until another accepted write; backups follow the operator's policy. Compact authenticated board-action pointers continue in normal audit history without the counters or client batch ID. Same-ID retry guarantees apply to retained receipts. For enhanced minimization, leave hooks disabled.

**Reads:** `GET .../overview/live` or `?before={positive event ID}` returns at most 80 projected rows, the project cursor and bounded worker signals. `GET .../overview/metrics` returns the measured aggregate. Real-time clients should use the existing compact `events/wait` cursor and refetch only on meaningful changes. The stock UI stops waiting when hidden or on exit, coalesces bursts, ignores heartbeat-only wakeups, backs off after errors, and never uses an LLM to watch status. One waiter per credential and eight globally: use a human project session to follow a worker, not that worker's busy credential. An aborted wait can take up to 10 seconds to release its server slot.

**Limits and next steps:** no raw screen/terminal monitor or always-on fleet collector. Larger deployments should add an incrementally maintained metrics cache (with comparison against the same exact attempt semantics); future adapter integrations should report only opt-in typed transitions and independently measured evidence, never scraped transcripts.
