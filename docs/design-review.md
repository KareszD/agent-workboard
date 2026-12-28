# Unslop review: what was wrong and what changed

This note records the design review behind the **unslop** pass on Agent Workboard
and the decisions the implementation follows. It is written for maintainers and
for anyone tempted to add another equal-weight panel to the main navigation.

## How the review was done

- Ran the v0.5.5 code locally against a disposable 15-task project with four
  workers, two submissions awaiting review, and data in every Overview panel.
- Captured every view at **1440 × 1000** and **390 × 844** in headless Chrome and
  compared them side by side.
- Read `web/index.html`, `web/styles.css` and `web/app.js` end to end, plus the
  shipped docs and browser smoke tests.
- Added an independent read-only critique to cross-check the first pass.

No live board, production database, credential or deployed instance was used.

| Overview after the pass | Review inbox 2.0 |
| --- | --- |
| ![Overview](images/board-desktop.png) | ![Review inbox](images/board-review.png) |

| Task drawer: evidence, decision bar, timeline | Mobile review inbox |
| --- | --- |
| ![Task drawer](images/board-drawer-timeline.png) | ![Mobile review inbox](images/board-mobile.png) |

## What was wrong

| # | Problem | Evidence before the pass |
| --- | --- | --- |
| 1 | **Numbers disagreed with each other** | Overview tiles showed *Ready 6 / Blocked 1* while Work queue showed *Ready 4 / Blocked 3*; the sidebar badge switched with the view. Agents showed one claim per worker, hiding a second active lease. |
| 2 | **The review loop — the owner's main job — was the weakest surface** | Review inbox was a six-column table with no summary or evidence, showed **Unassigned** for submitted work (the claim is cleared on submit; `review_evidence.submitted_by` was ignored), and required opening each task to see anything useful. In the drawer, Approve/Rework sat at the top and evidence was raw JSON far below the brief. |
| 3 | **No single answer to "what needs me now?"** | Eight equal KPI tiles came first. Overview, Mission control, Activity, Oversight "Command center" and Work queue repeated the same counts with different wording. |
| 4 | **Navigation and setup sprawl** | Eleven destinations; 6 Oversight tabs, 7 Settings tabs, 4 My-workspace tabs and 4 setup blocks overlapped. Setup put a **Legacy / advanced tokens** table first and had a stray **Sign out** button in its heading. |
| 5 | **Mobile navigation was broken** | Two horizontal scroller rows cut off *Workflows* and hid *Oversight*, *Agents* and *Activity*; ~185 px of chrome preceded content; nav text was 10–11 px; tables clipped. |
| 6 | **Visual noise and legibility** | 9–10 px uppercase eyebrows everywhere, caveat copy in nearly every panel ("No model is asked to narrate…", "does not verify a provider process…"), borders on borders, nested scrollbars, clipped metrics ("Median claim → submit 0s (5…"), and copy bugs such as `Lease Lease ends in 5m` and `1 templates`. |
| 7 | **Internals shown as content** | Activity opened with a cursor debugger (`Cursor 0`, `Wait up to 10s`) and pretty-printed JSON events above useful history. Mission control exposed raw signal internals beside headline metrics. |
| 8 | **Interaction friction** | No keyboard jump/command palette; browser Back did not move between views (`replaceState` only); periodic refresh rebuilt the view and dropped search focus; empty first projects got generic zero-state panels instead of a path to first value. |
| 9 | **Docs and code bloat** | README was 740 lines mixing quickstart, v0.1→v0.2 migration history, managed-update internals and backup recovery. `app.js` is one 308 KB file and `styles.css` 67 KB of appended layers. |

The pattern behind most of these: each subsystem was added as a new destination,
a new panel and a new paragraph of caveats, with no single owner of the daily
loop.

## Design principles for the pass

1. **Answer "what needs me?" first.** The landing view leads with decisions and
   blockers, not tables.
2. **One primary loop, everything else behind it.** Daily work is *Overview →
   Review inbox → Work queue / task drawer*. Fleet and configuration surfaces
   stay reachable but quieter.
3. **Progressive disclosure instead of walls of text.** Caveats become an
   "About this data" disclosure or short helper lines; debug and legacy tools
   move into `<details>`; empty panels disappear.
4. **One source of truth for numbers.** Lanes, badges, tiles and reviewer wait
   times are derived from the same task state.
5. **Calm, legible visuals.** 15 px base type, 12 px minimum for meaningful UI
   text, fewer uppercase labels, one strong action per view, no nested
   scrollbars, WCAG AA contrast in light and dark themes.
6. **Keyboard and mobile are first-class.** Command palette, visible shortcuts,
   real bottom navigation and sheets on small screens.
7. **Keep the safety model.** No auth, session, CSRF, update, lease or review
   fence may be weakened for visual convenience.

## What changed

### Information architecture and shell

- Sidebar is grouped into the daily loop (Overview, Work queue, Review inbox),
  Fleet (Agents, Mission control, Activity, Workflows) and Manage (Oversight,
  Members & setup, My workspace, Settings). Every existing view remains
  addressable through a `data-view` button.
- Mobile replaces the two scroller rows with an app bar and a fixed bottom tab
  bar (Overview, Queue, Review with count, Agents, More). The **More** sheet
  lists every destination plus theme, new-project and sign-out actions.
- Topbar gains a command palette trigger (`Ctrl/⌘ K`), contextual actions and a
  calmer title treatment. Browser Back and Forward now move between views, and
  periodic refreshes keep search focus instead of rebuilding the view.
- The Work queue's separate nav badge was removed: only the review count
  carries a badge because it is the one number that waits on a person.

### New feature: command palette

- `Ctrl/⌘ K` (or the topbar button) opens an accessible dialog that jumps to any
  view, runs quick actions (new task, theme, refresh, invite, copy agent setup,
  sign out) and opens any task in the loaded project by title, ID or feature.
- Arrow keys and Enter navigate; Escape closes and restores focus.
- `/` focuses the queue search when the user is not typing in a field.

### Overview: from KPI wall to "what needs me now"

- A **Needs your attention** queue comes first: submissions awaiting review,
  blocked or owner-held work, and expired leases, each with a direct open
  action. Workflow owner gates are not mistaken for plain owner holds: only an
  eligible gate appears (as **Owner gate**) and it links to the Review inbox
  where its decision lives.
- The eight KPIs remain (kept for the Overview API and tests) but are grouped
  in one compact strip. When task rows are loaded they are counted with the
  same `lane()` model as the Work queue, so the two views agree; otherwise
  they are honestly labelled "Queued" and "Marked blocked".
- Below: Active now, Recent activity, and the existing delivery-flow,
  contribution, consultation and progress panels. Metric definitions and
  caveats moved under **About this data** disclosures.
- Empty projects get a three-step **Get started** checklist (create a task,
  connect a worker, review the first submission) driven by real board state.

### Work queue, Agents and task drawer

- Cards put the title first, with priority, feature, scope, dependency and
  worker/lease metadata in a scannable hierarchy; Board/List views and filters
  keep their existing hooks. The five lane summaries are compact filter chips
  rather than oversized tiles.
- Agents now lists **every** lease held by a worker instead of only the first,
  and copy bugs (`Lease Lease ends…`, `1 templates`) are fixed.
- The drawer presents the review evidence as a real submission card (submitter,
  time, summary, evidence links, commit and branch), with Approve / Request
  rework next to it, followed by brief, facts, dependencies, file scope and a
  compact **Activity** timeline fetched from the new per-task endpoint. Empty
  notes, dependency and file-scope sections are hidden, and the "Add a note"
  form is collapsed until needed.

### New feature: Review inbox 2.0

- Submissions appear as rich review cards: title, priority, feature, submitter,
  submission time and waiting time, summary, evidence links and commit.
- Approve and Request rework are available inline through the existing review
  modals; workflow gates and workflow submissions keep their own sections.
- Backed by `GET /api/v1/projects/{project}/review`, which returns full task
  views including the complete `review_evidence` for every awaiting-decision
  task, oldest first. The UI falls back to the loaded task list if the endpoint
  is unavailable.

### New feature: task activity timeline

- `GET /api/v1/projects/{project}/tasks/{task}/activity` returns up to 50 safe,
  human-readable lifecycle events for one task (newest first, heartbeat noise
  excluded, credential-shaped strings never returned).
- The task drawer renders it as a vertical timeline and omits the section
  gracefully on older servers.

### Setup and secondary views

- Setup leads with a three-step quickstart (get a token, point the CLI at the
  project, wait for work) and copyable commands; the stray heading Sign out
  and duplicate heading Invite member are gone. Member/invite, autonomy, hooks,
  T3 Code, version and **Access tokens (advanced)** panels remain available
  with all copy hooks and test selectors, visually demoted instead of removed.
- Mission control's clipped metrics and overflow are fixed. Activity puts the
  event history first, prints readable event details instead of JSON, and moves
  cursor tooling into an **Advanced: live event cursor** disclosure.
  Workflows, Oversight, Agents, My workspace and Settings adopt the same visual
  system without changing their functional logic.
- Copy cleanups include `Lease ends in …`, `1 template`, clearer agent claim
  summaries and consistent counts.

### Visual system and accessibility

- New light/dark design tokens, typographic scale and spacing, 15 px body text,
  fewer uppercase micro-labels, clean focus rings, styled scrollbars, reduced
  motion support and safe contrast.
- One primary action per view; dialogs remain labelled and keyboard operable;
  horizontal overflow is checked at 390 px, 768 px and 1440 px.

### Documentation

- `README.md` now explains the product, quickstart, first loop and extension
  points in 188 lines instead of 743. Deep deployment, backup, restore and
  managed-update detail lives in [operations](operations.md).
- A new opt-in Chrome smoke (`tests/browser_unslop_smoke.py`) covers the
  redesigned daily loop, command palette, task timeline, inline approval and
  mobile More sheet.

## What was deliberately kept

- Auth, browser sessions, CSRF/browser-identity checks, one-time secret reveal,
  credential redaction, lease fencing, independent review rules, workflow
  engine, Oversight admission logic and managed-update machinery.
- Every existing route, `data-*` hook, global used by browser smoke tests and
  the API contract. New capabilities are additive.
- The single-file frontend served at `/app.js` and `/styles.css`, because
  prefixed, bridged and hosted deployments rewrite exactly those two assets.

## Verification

Checked on the integrated branch with disposable local data only:

- **Unit/API suite:** `python -m unittest discover -s tests` — **312 tests, OK**
  (baseline before this pass: 305). Includes the seven new contract tests for
  `/review` and `/tasks/{task}/activity`.
- **Browser smokes:** the new `tests/browser_unslop_smoke.py` passes. Twelve of
  the thirteen existing Chrome smokes pass on this machine; `browser_overview`
  passed on rerun after one timing failure under heavy parallel load.
  `browser_hosted_mcp_smoke.py` could not start here because the local OpenSSL
  build rejects `req -addext` — an environment limitation, not a code path
  changed by this pass.
- **Interaction sweep:** 26 end-to-end checks in headless Chrome against a
  populated demo project and an empty project, covering consistent totals,
  Review inbox cards, inline approval, drawer evidence order and timeline,
  command palette page/task jumps, Back/Forward, `/` search focus, theme
  persistence, setup, first-run checklist and the mobile More sheet — all
  passed with zero script or console errors.
- **Layout sweep:** every view at 1440 × 1000, 768 × 1024 and 390 × 844: no
  page-level horizontal overflow, no rendered UI text below 11 px in the swept
  regions, and no script errors. Intentional inner scrollers (board columns,
  wide tables, tab strips) stay inside their containers.
- **Contrast:** main token pairs measure 5.53–15.25:1 in light and 6.70–15.93:1
  in dark.
- **Post-review fixes:** an independent adversarial review of the integrated
  diff found no Critical or auth/secret-exposure issue. The actionable findings
  were fixed and rechecked: posting a note now clears the form (covered by the
  extended browser smoke), the Overview treats eligible workflow gates as
  **Owner gate** items instead of owner holds and uses an honest fallback when
  task rows are unavailable, drawer actions use the fresh task detail rather
  than a stale redacted review copy, Mission-control drawers can open the
  approval modal again, and redaction no longer mangles ordinary phrases such as
  "bearer token handling" or 43-character camel-case identifiers.

## Not done / limits

- This pass did not deploy, publish or update any live Workboard instance, and
  did not run a human usability study.
- The frontend still lives in `app.js` / `styles.css`; a module split needs
  coordinated bridge and proxy changes and is left as a follow-up.
- Workflows, Oversight, My workspace and Settings received the new visual
  system and lighter headings, not new layouts. Their logic is unchanged.
- On mobile the top app bar still uses a second row for Refresh, Invite and New
  task; it wraps cleanly at 390 px but is a candidate for a future overflow
  menu.
- For owners and admins, Overview "Needs your attention" item names (re-read
  on each refresh, now in parallel with the live feed) and the command palette's
  task search read the task list on demand. Like opening the Work queue, that
  read may expire a lease whose time has just run out; viewer sessions never
  trigger it and keep stored-status labels instead. Very large projects may
  prefer the stored-status fallback if that read becomes expensive.
- `GET /projects/{project}/review` returns at most 100 full task views per
  request (the UI uses the default 50) and redacts credential-shaped text by
  pattern before returning it (tuned so ordinary phrases such as
  "bearer token handling" or camel-case identifiers survive); task detail still
  returns the underlying text unchanged, and an unterminated private-key header
  is treated conservatively. `activity` excludes workflow start/hold/resume
  events that are not tied to a task, and reads the project's event history
  without a new index to keep the schema unchanged.
- Fake in-app notification delivery, remote provider launch and billing/quota
  attestation remain out of scope, as before.

## Follow-up 0.5.6: making the first five minutes work

The 0.5.5 redesign made the board look calmer but still left a new owner asking
*where do I click to connect an agent, and where do I review things?* Version
0.5.6 closes that gap:

- **Connect an agent is one place and two copyable steps.** Overview (when no
  agent is connected), Work queue, Agents and Setup all offer **Connect an
  agent**. It names the agent, creates one project-scoped token through the
  existing secure mint, then shows a terminal command that writes the token to a
  private `~/.workboard/agent.env` file and a short **token-free** prompt to
  paste into Claude Code, Codex, Cursor or any command-capable agent. The token
  is shown once and cleared from the page/copy map when the dialog closes.
- **Connected agents are visible immediately** under **Agents → Agent
  connections** (waiting for first task, active, or revocable) instead of only
  appearing after a claim.
- **Only four primary views:** Overview, Work queue, Review inbox and Agents.
  Mission control, Activity, Workflows, Oversight, Setup, My workspace and
  Settings live under a collapsed **More tools** sidebar group (and the mobile
  More sheet). The default "Manual / direct" routing bar no longer appears
  until routing is actually configured.
- **Review everything in one place:** Review inbox adds **Recent decisions**
  under the pending queue so approved work and evidence stay one click away.
- **Faster large boards:** Work queue renders the 20 most recent Done cards
  with an explicit "Show all N done tasks" toggle (and the same cap in list
  view), instead of mounting hundreds of finished cards at once.
- Added the opt-in Chrome smoke `tests/browser_connect_smoke.py` covering the
  whole flow from empty project to approved result, plus token clearing and
  primary navigation.

