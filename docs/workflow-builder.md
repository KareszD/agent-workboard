# Visual workflows and independent review

Workflows are versioned, project-scoped task graphs. Choose **Workflows** in
Workboard. A project Viewer or Contributor can inspect published templates and
runs. Owners and administrators can build, publish, preview and start, hold or
resume admission, and decide eligible review gates. This is separate from
connecting a local runner: the board does not start a provider remotely.

## Build and publish

- Inspect the built-in **Quality pipeline**. Implement finishes and receives
  approval before Test and Critic become eligible. The latter can execute in
  parallel if their routing, independence and file-lock constraints allow. Fix
  follows both, then an explicit human gate closes the run.
- Copy the built-in template or choose **New template**. Edit each graphical
  node or its accessible step row. Add or remove typed steps (work, implement,
  test, critic, fix, human gate), select prerequisites, and add an optional
  independent-from constraint. Changing a step's stable key updates references;
  deleting removes references, so reconnect the remaining graph before publish.
- A valid template has 2–32 steps and exactly one terminal human gate. Unknown
  dependencies, cycles, duplicate references and invalid independence fail
  validation. A critic must be independent of upstream execution credentials.
  The server validates every publish; browser validation is advisory.
- An independence constraint means a different execution credential from every
  recorded attempt of the referenced upstream step, not a guarantee of different
  humans, machines, providers or models. Optional effort hints are inert text;
  a local operator's trusted configuration selects models. File scope uses the
  existing board reservation rules. Pinned machines are configured per created
  task, not embedded in reusable templates.
- Publishing creates an immutable version. Existing runs never change when a new
  version is published. Select an earlier version to inspect it or preview a run.
  Unsaved drafts in the UI are session memory, not persisted templates.

## Preview and run safely

Choose **Preview run**, enter a title, optional shared brief and request key.
Preview shows all generated task briefs and step prerequisites without creating
or claiming tasks. Explicitly confirm **Start run** to create the full DAG in a
single durable transaction. An already authorized local worker may subsequently
claim eligible work; no remote process launch is performed by preview or start.

If a start response is lost, the browser retains the non-secret request key in
its tab for the same project/member/template version. Keep the same title,
brief and key when reconciling; an exact replay returns the prior run, while a
changed request with that key is rejected. Check the run list first. A new task
batch requires a new key. The browser does not persist the brief or bearer token.

Run diagrams display the server's actual state (including waiting dependencies,
routing/file blockers, active worker, submission, review and final approval).
Use **Hold new work** to stop new claims without revoking existing exact leases;
workers can still checkpoint and submit. **Resume admission** allows eligible
new claims. Neither button cancels or starts a process on another computer.

## Human review

The **Review inbox** shows workflow submissions separately from ordinary tasks,
including exact attempt/submission identifiers and current approval eligibility.
Open a task to inspect its brief, checkpoint, evidence and notes. Approval and
rework submit exactly the displayed attempt and submission, so a delayed
approval cannot accidentally close a newer attempt. A separate eligible owner
must approve a workflow submission; a human can review their own paired child
runner's evidence but may not approve their own human execution submission.
Critic independence and review authority are enforced in the backend.

The final human gate remains unclaimable. Once all prerequisites are approved,
open the run from the inbox to inspect the gate and decide. It uses exact gate
attempt and reviewer eligibility. **Rework from step** lists the selected work
step and descendants that would reopen. It requires a reason, preserves earlier
evidence in history, and increments affected attempts atomically. Active or
submitted work and external task dependencies can block an unsafe reset. A
completed run is immutable; create a new run for another delivery.

For exact REST contracts and migration notes, see [workflow engine](workflow-engine.md).

## Task conversations and compact event cursor

In the task inspector, open **Task conversation** to see project-visible
structured messages. Discussion and escalation may mention real scoped project
actors. Owners can record an advisory decision, and all authorized writers can
acknowledge a specific immutable message. An advisory decision is not actual
approval. A fenced handoff is visible in the conversation but is authored from
the worker's local scoped API using its current exact lease. The browser never
asks for a lease secret or transfers work merely by posting. Old task notes
remain available separately. Message text is untrusted and rendered literally.

In **Activity**, the compact event feed can read bounded pages from cursor zero,
start at the current latest cursor (skip older history explicitly), or wait up
to ten seconds for new durable events. Exact message and workflow references
can be opened within the same project. These are deterministic read-only
operations; no model, external notification or remote launch is triggered.
See [structured task conversations and compact event wake](task-collaboration.md)
for the exact API and worker-side handoff proof.

Future model routing, budgets, supervisor and project knowledge features are separately tracked in the [roadmap](roadmap.md).
