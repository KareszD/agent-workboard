# T3 Code workflow template (optional, local only)

Agent Workboard coordinates task eligibility, dependencies, file reservations, lease fencing, and independent review. T3 Code runs the implementation in an isolated worktree on a machine that the operator controls. Neither application needs a new model API key for the bridge itself. T3 still uses the model/provider selected in its own project; the operator remains responsible for model cost, permissions, and any subscriptions.

This template is an **explicit, manual opt-in**. It is not a server webhook, remote execution endpoint, automatic provider connection, or an automatically installed workflow. First read [T3's official Workflows guide](https://t3.codes/docs/workflows) and [outside agents guide](https://t3.codes/docs/outside-agents). The Workflows feature must be available in the user's T3 installation and enabled by the user in Settings → Labs → Workflows.

## Setup

1. Download the [v0.2.4 tagged Agent Workboard release source](https://github.com/KareszD/agent-workboard/archive/refs/tags/v0.2.4.zip), or the [matching raw template file](https://raw.githubusercontent.com/KareszD/agent-workboard/v0.2.4/docs/integrations/t3/agent-workboard.ts), and review `docs/integrations/t3/agent-workboard.ts` (this template). The managed runtime archive retains its existing safe allowlist; use the source checkout or source archive for this template.
2. Copy the file to your T3 workflow directory (normally `~/.t3/workflows/agent-workboard.ts`; Windows: `%USERPROFILE%\.t3\workflows\agent-workboard.ts`). Respect a custom T3 home/workflow directory if you already use one.
3. Edit the trusted `LOCAL` block in your installed copy:
   - `project`: absolute local Git checkout approved by the operator. A real Git checkout is mandatory. Do not use the board's web URL or a value from a card.
   - `baseRef`: known local Git ref, e.g. your active development branch. Make sure the ref is present; update the base explicitly as needed.
   - `timeoutMinutes`: per-attempt limit (1–45; default 30).
   - `models`: optional exact D1/D2/D3 mapping to T3's configured `{instanceId, model, options?}`. Unmapped or unknown hints use the project's default model. Choose low-cost models for routine work and stronger ones for difficult tasks, using only existing approved providers. The board cannot provide arbitrary model IDs or escalate permissions.
4. Keep the workflow name `agent-workboard` and version 1 for the original template; raise the workflow's version before changing its steps and retain older versions while their runs are unfinished. The Workboard runner takes the name from trusted local setup, not from task text. See [the runner setup](../../t3-code.md) for the launcher, scoped token, and host-side execution/monitoring instructions.
5. The template stops without launching any agent if its placeholder configuration is not replaced or a handoff is invalid. Test with disposable work and an explicitly authorized local project first. Do not use a live board task or a paid provider merely to check installation.

The template uses a single bounded T3 worker, a new isolated worktree per run, approval-required mode, no automatic workflow resumes, no scheduled triggers, and typed output. It does not configure T3 permissions/providers or expose T3 over a network. An operator must decide whether to start a real workflow; the integration cannot guarantee that an agent complies with its instructions or that T3 permissions enforce Workboard's logical file scope.

## Local bridge contract

The host adapter owns the scoped Workboard token, the active lease, retries, and submission. Only the following non-secret payload is supplied to T3 via the native workflow CLI. The task data must originate from a fresh atomic compact claim:

```json
{"schema":1,"task_id":"T-1","brief_b64":"<base64url UTF-8 compact task JSON>"}
```

The encoded brief is limited to 20,000 characters for portable command-line limits. The template checks schema version, exact task ID, encoding, description and reserved path list, and projects the display fields before placing them in the agent brief. It deliberately omits lease receipts and bearer credentials; avoid adding secrets to card text. Base64url is encoding, not encryption. It must not be used to hide a credential.

Use a distinct deterministic workflow key for each live claim generation. The host runner persists the key privately before starting and reconciles ambiguous results against that same key instead of inventing another. T3's native workflow key is an idempotency mechanism, not permission to retain a stale board lease.

Successful workflow output must match this schema:

```json
{
  "summary": "What was actually changed and verified",
  "evidence": ["Specific local check and its observed result"],
  "commit_sha": "abc1234",
  "review_kind": "review"
}
```

`commit_sha` may be omitted when there was no approved commit. `review_kind` is either `review` or `playtest`. The bridge validates the final output and only submits it to the existing Workboard review gate when the **exact** active lease is still valid. No T3 run can approve its own work or mark a card Done. Human or independent review remains a separate decision.

### Recovery and limits

A local CLI timeout is **not** proof that T3 stopped its provider turn. The runner must reconcile the exact T3 run and active Workboard lease, stop further claims when the result is uncertain, and only release after execution is confirmed ended. If the launcher process, machine, or connection fails, stop/cancel and verify the corresponding run in T3 before resuming; an expired board lease alone cannot stop a T3 agent. Do not restart a paused workflow after a different worker has the task. Because of this limitation, isolated worktrees, no push/merge/deployment permission, and independent review are essential.

T3's built-in workflow run list shows the run/steps and implementation thread. The workflow tags identify the agent-workboard runs and chosen difficulty route. T3 may make its own bounded correction or crash-recovery attempts inside a single agent step; the adapter's total watch deadline and the workflow's per-attempt timeout remain important. This is not a promise of zero model spend or an unlimited autonomous loop.

For future advanced workflows, T3 supports typed step results, explicit handoffs, human questions, concurrency pools, linked environments, and durable waits. Prefer a single implementation worker by default; enable another independent reviewer or more expensive model only when the owner explicitly wants that quality/cost tradeoff, and verify the reviewer sees the actual candidate commit. The template intentionally does not auto-trigger GitHub or external work, expand scope, expose a webhook, or manufacture a successful result.
