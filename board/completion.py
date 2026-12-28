"""Explicit project completion policies. Direct completion is not approval.

No new capability comes from card text. A project owner/admin must opt in;
all writes use the board transaction, current scoped principal and lease fence.
"""
from __future__ import annotations

from .domain import BoardError, _bool, _decode, _id, _iso, _only, _text

MODES = ("review_required", "own_claims", "project_agents")
MAX_BATCH = 1000
METHODS = ("owner_marked", "agent_claimed", "agent_project")
SCHEMA = """
CREATE TABLE IF NOT EXISTS workboard_completion_policies (
 project_id TEXT PRIMARY KEY REFERENCES workboard_projects(id) ON DELETE CASCADE,
 mode TEXT NOT NULL CHECK(mode IN ('review_required','own_claims','project_agents'))
);
CREATE INDEX IF NOT EXISTS workboard_completion_event_task ON workboard_events(project_id,task_id,id);
CREATE TABLE IF NOT EXISTS workboard_direct_completions (
 project_id TEXT NOT NULL, task_id TEXT NOT NULL,
 method TEXT NOT NULL CHECK(method IN ('owner_marked','agent_claimed','agent_project')),
 actor_id TEXT NOT NULL, actor TEXT NOT NULL, at TEXT NOT NULL, note TEXT NOT NULL,
 PRIMARY KEY(project_id,task_id),
 FOREIGN KEY(project_id,task_id) REFERENCES workboard_tasks(project_id,id) ON DELETE CASCADE
);
"""


def policy(c, project):
    row = c.execute("SELECT mode FROM workboard_completion_policies WHERE project_id=?", (project,)).fetchone()
    return row[0] if row else "review_required"


def policy_view(board, c, project, principal):
    mode = policy(c, project)
    role = board._role(principal)
    return {"mode": mode, "can_manage": role in ("admin", "owner"),
            "can_finish_claim": role == "agent" and mode != "review_required",
            "can_finish_project": role in ("admin", "owner") or role == "agent" and mode == "project_agents",
            "max_batch": MAX_BATCH}


def task_view(c, row):
    if row["status"] != "done":
        return None
    found = c.execute("SELECT method,actor,at,note FROM workboard_direct_completions WHERE project_id=? AND task_id=?",
                      (row["project_id"], row["id"])).fetchone()
    if found is None:
        return None
    # Comments can update updated_at after Done. Identify the last actual
    # lifecycle transition instead, including legacy imports/reopens.
    latest = c.execute("""SELECT type FROM workboard_events WHERE project_id=? AND task_id=? AND type IN
        ('completed_direct','approved','claimed','released','lease_revoked','lease_expired',
         'rework_requested','submitted','workflow_step_reopened','workflow_gate_approved',
         'workflow_gate_rework','task_created','task_edited','task_done','task_rework','task_playtest')
        ORDER BY id DESC LIMIT 1""", (row["project_id"],row["id"])).fetchone()
    return dict(found) if latest and latest[0]=="completed_direct" else None


def is_route(tail):
    return tail == ["completion-policy"] or tail == ["tasks", "complete-bulk"] or (
        len(tail) == 3 and tail[0] == "tasks" and tail[2] == "complete")


def _agent_runner(board, c, project, principal, runner_id, now):
    # Administrative completion is not a provider launch, but a registered
    # machine still cannot impersonate another machine or bypass approval.
    registry, _ = board._runner_views(c, project, principal, now)
    own = {key: r for key, r in registry.items() if r["owned"]}
    if own or principal.get("credential_kind") == "runner":
        if runner_id not in own:
            raise BoardError(403, "Registered credential requires its own runner_id")
        reason = board._runner_unavailable(own[runner_id])
        if reason:
            raise BoardError(409, reason)
    elif runner_id is not None:
        raise BoardError(403, "Runner is not bound to this scoped agent credential")


def _batch(board, c, project, ids, body, principal, now):
    _only(body, {"note", "leases", "runner_id", "override_active", "override_holds"})
    role = board._role(principal)
    board._permit(principal, "admin", "owner", "agent")
    manager = role in ("admin", "owner")
    mode = policy(c, project)
    if not manager and mode == "review_required":
        raise BoardError(403, "This project requires review; submit your work instead")
    note = _text(body.get("note", ""), "note", maximum=8000)
    override_active = _bool(body.get("override_active", False), "override_active")
    override_holds = _bool(body.get("override_holds", False), "override_holds")
    if not manager and (override_active or override_holds):
        raise BoardError(403, "Only an owner or admin may override an active lease or owner hold")
    if not isinstance(ids, list) or not 1 <= len(ids) <= MAX_BATCH:
        raise BoardError(400, f"Select 1-{MAX_BATCH} task IDs")
    ids = [_id(value) for value in ids]
    chosen = set(ids)
    if len(chosen) != len(ids):
        raise BoardError(400, "Task IDs must be unique")
    leases = body.get("leases", {})
    if not isinstance(leases, dict) or set(leases) - chosen:
        raise BoardError(400, "Lease receipts must refer to selected tasks")
    runner = body.get("runner_id")
    if runner is not None:
        runner = board._runner_id(runner)
    for value in leases.values():
        if not isinstance(value, dict):
            raise BoardError(400, "A lease receipt must be an object")
        _only(value, {"lease_id", "runner_id"})
        if value.get("runner_id") is not None:
            board._runner_id(value["runner_id"])
    if manager and runner is not None:
        raise BoardError(400, "A manager override does not use a runner identity")

    # Expiry, validation and the entire selection commit atomically. An invalid
    # member, changed receipt, workflow gate or unresolved dependency rolls back.
    board._expire(c, project, now)
    rows = {r["id"]: r for r in board._rows(c, project)}
    workflow_ids = {r[0] for r in c.execute("SELECT task_id FROM workboard_workflow_steps WHERE project_id=?", (project,))}
    changed, unchanged = [], []
    needs_project_access = False
    for task_id in ids:
        if task_id not in rows:
            raise BoardError(404, "Task not found")
        row = rows[task_id]
        if row["status"] == "done":
            if task_id in leases:
                raise BoardError(409, "Lease is no longer active")
            unchanged.append(task_id)
            continue
        if task_id in workflow_ids:
            raise BoardError(409, f"{task_id} belongs to a workflow; use its review and gate decisions")
        if row["owner_hold"] and not (manager and override_holds):
            raise BoardError(409, f"{task_id} is on owner hold")
        for dep in _decode(row["depends_on"], []):
            if dep not in rows or (rows[dep]["status"] != "done" and dep not in chosen):
                raise BoardError(409, f"{task_id} depends on {dep}; select that prerequisite too or complete it first")
        lease = leases.get(task_id)
        overridden = False
        if row["status"] == "in_progress":
            if lease is not None:
                board._assert_lease(row, lease, principal, now)
                board._assert_runner_claim(c, project, row, lease.get("runner_id", runner))
                method = "owner_marked" if manager else "agent_claimed"
            elif manager and override_active:
                method, overridden = "owner_marked", True
            else:
                raise BoardError(409, f"{task_id} has an active lease; its holder must finish it or an owner must explicitly revoke it")
        else:
            if lease is not None:
                raise BoardError(409, "Lease is no longer active")
            if manager:
                method = "owner_marked"
            elif mode == "project_agents":
                method = "agent_project"
                needs_project_access = True
            else:
                raise BoardError(403, "This project only permits direct completion of your own active claims")
        changed.append((row, method, overridden))
    if not manager and needs_project_access:
        _agent_runner(board, c, project, principal, runner, now)

    # A legacy malformed dependency cycle must not be bypassed by selecting it
    # wholesale. Resolve prerequisites deterministically before unblocking work.
    pending = {row["id"]: (row, method, override) for row, method, override in changed}
    ordered = []
    while pending:
        eligible = [task_id for task_id, (row, _, _) in pending.items()
                    if not any(dep in pending for dep in _decode(row["depends_on"], []))]
        if not eligible:
            raise BoardError(409, "Selected tasks contain a dependency cycle")
        for task_id in eligible:
            ordered.append(pending.pop(task_id))
    at = _iso(now)
    actor_id, actor = board._principal_id(principal), board._principal_name(principal)
    completed = []
    for row, method, overridden in ordered:
        task_id = row["id"]
        board._clear_lease(c, project, task_id, "done", at)
        if row["owner_hold"]:
            c.execute("UPDATE workboard_tasks SET owner_hold=0 WHERE project_id=? AND id=?", (project, task_id))
        c.execute("INSERT INTO workboard_direct_completions VALUES(?,?,?,?,?,?,?) ON CONFLICT(project_id,task_id) DO UPDATE SET method=excluded.method, actor_id=excluded.actor_id, actor=excluded.actor, at=excluded.at, note=excluded.note",
                  (project, task_id, method, actor_id, actor, at, note))
        if note:
            board._comment(c, project, task_id, principal, note)
        # Never fabricate review_evidence, a submitted or an approved event.
        board._event(c, project, task_id, "completed_direct", principal,
                     {"method": method, "previous_status": row["status"], "note": note,
                      "lease_overridden": overridden, "previous_worker": row["worker"] if overridden else None,
                      "hold_overridden": bool(row["owner_hold"])}, at)
        completed.append(task_id)
    return {"completed": completed, "already_done": unchanged, "count": len(completed)}


def handle(board, c, method, project, tail, query, body, principal, now):
    if query:
        raise BoardError(400, "Completion routes do not accept query parameters")
    if tail == ["completion-policy"]:
        if method == "GET":
            return {"completion_policy": policy_view(board, c, project, principal)}
        if method != "PATCH":
            raise BoardError(405, "Method not allowed")
        board._permit(principal, "admin", "owner")
        _only(body, {"mode"})
        mode = body.get("mode")
        if not isinstance(mode, str) or mode not in MODES:
            raise BoardError(400, "Unknown completion policy")
        old = policy(c, project)
        if mode != old:
            c.execute("INSERT INTO workboard_completion_policies VALUES(?,?) ON CONFLICT(project_id) DO UPDATE SET mode=excluded.mode", (project, mode))
            board._event(c, project, None, "completion_policy_changed", principal, {"previous_mode": old, "mode": mode})
        return {"completion_policy": policy_view(board, c, project, principal)}
    if method != "POST":
        raise BoardError(405, "Method not allowed")
    if tail == ["tasks", "complete-bulk"]:
        payload = dict(body)
        ids = payload.pop("task_ids", None)
        return _batch(board, c, project, ids, payload, principal, now)
    task_id = _id(tail[1])
    payload = dict(body)
    if "lease_id" in payload:
        if "leases" in payload:
            raise BoardError(400, "Provide one lease receipt")
        payload["leases"] = {task_id: {"lease_id": payload.pop("lease_id"), "runner_id": payload.get("runner_id")}}
    result = _batch(board, c, project, [task_id], payload, principal, now)
    return {**result, **board._get_task_result(c, project, task_id)}
