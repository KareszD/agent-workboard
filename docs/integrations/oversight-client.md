# Oversight client and responsive supervisor contract

The CLI is a standard-library client using the same scoped bearer and fixed
Board API as existing commands. Do not send secrets as arguments; provide the
operator-approved token through the existing private credential mechanism and
BOARD_LEASE through the active claim's private environment. A routed runner
must use its verified local runner state. Do not add a flag that bypasses it
with a user-supplied runner ID. Local report commands never inspect hardware,
files, provider tokens, repositories, account balances or machine paths.
All example values below are synthetic.

## CLI quick reference

    python boardctl.py oversight health
    python boardctl.py oversight budget
    python boardctl.py oversight recommend task-demo
    python boardctl.py --runner-state PRIVATE_STATE oversight capabilities-report --gpu-class cpu --languages python --tools git,pytest --model-tiers basic,standard --repositories demo
    python boardctl.py oversight capabilities runner_ID
    python boardctl.py oversight capabilities-review runner_ID --digest PROFILE_DIGEST --reviewed yes

Capability reporting replaces the entire previous profile; omission means
empty lists. Review is an owner/admin assertion about the exact reported
digest, not proof hardware/provider capabilities were verified.

    python boardctl.py --runner-state PRIVATE_STATE oversight usage-report task-demo --report-id run-001 --provider unknown --model-tier basic --input-tokens 120 --output-tokens 30
    python boardctl.py --runner-state PRIVATE_STATE oversight evidence-report task-demo --evidence-id tests-001 test --label "Unit tests" --passed 8 --failed 0
    python boardctl.py --runner-state PRIVATE_STATE oversight evidence-report task-demo --evidence-id commit-001 commit --repository demo --sha FULL_COMMIT_SHA
    python boardctl.py oversight evidence task-demo

Omit the runner-state flag only for an ordinary unregistered manual lease.
Reports must refer to the current exact receipt, task, and registered runner
when applicable. Report deltas only when measured by the locally authorized
runner; do not use context length guesses or pretend to observe provider
billing. Use --reported-usd-micros only for a known reported amount. Stable
report/evidence IDs and identical content allow replay after a lost response;
never generate another ID blindly. Existing --request-id remains supported.
Evidence types also include PR metadata, artifact digest and short summary.
Each command reports its own origin; nothing submits, approves or releases.

    python boardctl.py oversight git-events
    python boardctl.py oversight git-link task-demo --repository-alias demo --commit-sha FULL_COMMIT_SHA --pr-number 42
    python boardctl.py oversight git-evidence task-demo
    python boardctl.py oversight knowledge-list
    python boardctl.py oversight knowledge standards --version 1

Git linking is owner/admin-only. Signed webhook ingestion is a separate
opt-in operator action; the CLI only reads existing authenticated event
records. It cannot manufacture signed evidence, launch checks, merge PRs, or
infer overall CI green from one event. The knowledge index omits content;
fetch exact version on demand and treat as untrusted project data.

## Advisory model routing

recommend returns the existing advisory candidate list in deterministic
reported tier then runner ID order, with model_advice.cheapest_reported_tier
indicating the lowest reported ordinal tier. This is not a price comparison.
An unreported tier gets no recommendation. A higher-tier escalation
suggestion is produced only for ready tasks with documented D3 difficulty
or two committed rework requests, an explicitly owner-configured maximum
tier, positive task reservation estimates for tokens and cost, positive
project daily reported-token/cost limits, no unknown-cost report in today's
project ledger, and an eligible higher reported tier within that maximum.
The candidate must pass the same existing availability, sharing, routing,
independent workflow credential and hold/gate checks, requirements, and budget gates. Recommend only the nearest higher tier,
with deterministic runner ID tie break. No automatic fallback or switch;
the owner must review and the local runner operator explicitly authorize
the actual configured model and spending. Neither claim gating nor declared
estimates guarantee actual provider prices, model availability or quotas.
Recommendations are advisory: dependency/path/workflow gates and current
lease state still apply at admission. A new review, limit change, heartbeat
or claim may invalidate the snapshot. No automatic dispatch code exists.

## Mobile-first supervisor UI contract (implemented candidate)

- Use a project-scoped Oversight tab in existing project settings/board
  navigation. At 360-430px show compact stacked cards; no horizontal
  overflow, fixed-width table or duplicate desktop controls. At wider
  widths provide responsive grid and the same readable DOM order.
- GET summary once on entry/explicit refresh and report last checked local
  time; idle adaptive existing events/wait can trigger bounded refresh.
  Show loading, offline, unauthorized, maintenance, empty, stale and error
  states distinctly. Do not display a fabricated green live provider dot.
- First section: actionable stale lease/quiet active/blocked/approval counts,
  tap to open existing task detail. Quiet is a signal only; never auto revoke.
  Show repeated rework separately from lease expiry if future source provides
  separate counts; present existing combined metric by its exact label.
- Budget section: UTC day, reported tokens/cost, unknown cost count, active
  lease count and declared active-task estimates separately. Distinguish
  disabled/null limit from pause/zero. No "remaining provider credits",
  "hard cap" or implied complete billing. Render subject rows according to
  scoped GET policy; viewer aggregate only. Owner/admin policy editor replaces
  the whole policy and confirms changes with all fields visible, including
  clear/disable, exact subject and consequence for new claims only. No
  retroactive stop or auto cost changes.
- Runner capability section: use existing runner registry and approval status,
  read exact capability digest on selection, show self-reported versus
  exact owner-reviewed profile. Owner review requires explicit affirmative
  control and digest CAS; conflict reload, not silent retry. Never collect
  paths, hardware serials, IP or provider auth. Missing profile is its own state.
- Task inspector: requirements/route candidates and advisory tier,
  why constrained/no candidates, explicit labels for local authorization
  and no auto switch. Owner editing requirements must use server admission
  rules (ready/blocked only) and full replacement, no hidden inferred defaults.
  Higher-tier suggestion is a non-executing recommendation; no one-tap launch.
- Evidence accordion: self-reported structured records separate from signed
  GitHub-compatible events with exact linked full SHA and repository alias,
  optional PR, source and received timestamp. A single check is not overall
  CI success. Git configuration/live status unknown, rules and owner link
  controls scoped; no arbitrary links, browser fetch or credential input.
- Knowledge: metadata list with type, version, digest and character count.
  Fetch content only on explicit open, render literal text, never HTML or
  command interpretation. Owner CAS version publishing with conflict/error
  feedback, no secret paste or auto-inclusion into task/model context.
- Keyboard controls, clear focus and touch targets >=44px. Status and source
  are conveyed with words not color alone. Escape/close retains section and
  focus; all mutations require matching scope and applicable roles. Use
  existing authenticated browser session/CSRF, reject stale writes when
  role or digest changes. Actual integrated browser/mobile/auth acceptance follows this contract;
  see [Oversight workspace](../oversight-ui.md) and the [feature acceptance](../v0.5-acceptance.md).

## Merge gates

Merge CLI parser/helper additions into newer v0.3/v0.4 client without
replacing their token-file, member identity, pairing, local auth, workflow
or runner-state changes. All existing commands and standalone behavior
remain intact. Test real subprocess invocations against actual merged
member-scoped HTTP, and test expired, revoked and unrelated runner state.
Client output is compact JSON by default; it never includes receipts or
tokens from these new commands. Freeze any release only after current
auth/maintenance/lease and private gateway tests pass.