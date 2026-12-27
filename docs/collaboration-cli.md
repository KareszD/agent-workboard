# Agent CLI: workflows, task collaboration and cursor events

The stdlib `boardctl.py` works against a v0.4 server with ordinary scoped
`BOARD_TOKEN` or the protected paired `BOARD_TOKEN_FILE` from v0.3. Keep the
same global `--runner-state FILE` for registered lease actions. Do not copy
credentials into commands, messages, tasks, source, or logs.

## Agent reads and structured collaboration

```sh
python boardctl.py workflow templates
python boardctl.py workflow template quality-pipeline --version 1
python boardctl.py workflow list
python boardctl.py workflow show RUN_ID
python boardctl.py chat actors --limit 50
python boardctl.py chat list TASK_ID --after 0
python boardctl.py chat show TASK_ID MESSAGE_ID
python boardctl.py chat post TASK_ID --message-key UNIQUE_KEY --body "Tests ready" --mention MEMBER_ID
python boardctl.py --runner-state PRIVATE_STATE chat handoff TASK_ID --message-key UNIQUE_KEY --progress "Parser tested" --file src/parser.py --next-action "Independent review" --target MEMBER_ID
python boardctl.py chat escalation TASK_ID --message-key UNIQUE_KEY --body "Awaiting decision" --category review --priority P1 --requested-decision "Approve the test scope"
python boardctl.py chat ack TASK_ID --message-key UNIQUE_KEY --reference-id MESSAGE_ID
```

For each mutation choose and retain a distinct stable message key before
sending. If outcome is uncertain, repeat the exact command and key; never
invent a new key just to retry. The message key is a durable operation
identifier, not a credential. The handoff reads its private exact receipt
from `BOARD_LEASE`; there is deliberately no command-line lease flag.
For bound claims the existing private runner state supplies the runner ID;
the server rechecks the exact credential, current task lease and runner.
A handoff is an advisory record, not a release, transfer, checkpoint,
approval or lease renewal. Use the existing lifecycle commands separately.
All chat is visible to authorized project readers. Mention IDs come from
the scoped actor directory, not access tokens. Files are relative logical
repository references, never absolute local paths.

Owner-only advisory decision uses `chat decision TASK_ID --message-key
UNIQUE_KEY --body TEXT --disposition recorded --confirm`. This is not a
binding workflow or task approval.

## Deterministic local cursor consumer

```sh
python boardctl.py event feed --since 0 --limit 50
python boardctl.py event wait --since LAST_PROCESSED_CURSOR --timeout 10 --limit 50
```

Save the returned `next_cursor` after processing and keep paging while
`has_more` is true. Do not jump to `latest_cursor` when more data exists.
Resolve only needed task, workflow or chat-message references. The compact
feed contains no message body or raw event details. Wait is a single
bounded read-only call, not a polling agent, and respects revocation,
scope, maintenance and the shared wait cap. Stop on draining and on
authority failures; do not keep asking a model to poll. This is not a
server-side notification, external event dispatch or automatic Dot wake.
The legacy `events` command still works as before.

## Explicit workflow owner commands

Preview is read-only and requires owner authority. Run creation must use
the exact preview's template version and digest, a stable run key and
explicit confirmation. Publish a locally reviewed JSON definition with
the same versioned schema documented in workflow-engine.md.

```sh
python boardctl.py workflow publish --definition TEMPLATE.json --confirm
python boardctl.py workflow preview quality-pipeline --version 1 --title "Quality delivery"
python boardctl.py workflow start quality-pipeline --version 1 --title "Quality delivery" --template-digest PREVIEW_DIGEST --run-key UNIQUE_RUN_KEY --confirm
python boardctl.py workflow hold RUN_ID --reason "Review pause" --confirm
python boardctl.py workflow resume RUN_ID --reason "Resume approved" --confirm
python boardctl.py workflow decision RUN_ID GATE_KEY --attempt CURRENT_ATTEMPT --note "Reviewed evidence" --confirm
python boardctl.py workflow rework RUN_ID GATE_KEY --attempt CURRENT_ATTEMPT --rework-step UPSTREAM_KEY --note "Fix failed evidence" --confirm
```

Owner work-step approval uses normal `approve TASK_ID --note TEXT
--expected-attempt NUM --expected-submission-id NUM`; rework uses the same
two proof fields with `rework`. These values are returned by the exact
current task/run read. Gate approval/rework is a separate workflow action.
No command starts an agent, chooses a model or grants authority.
`--confirm` is explicit command intent, not a substitute for human consent.
Server roles, requester routing, independent critic constraints,
credential separation and current review proof remain authoritative.
