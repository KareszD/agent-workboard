"""Opt-in, exact-submission independent review by a scoped agent credential.

This is not a direct completion policy, a new role or a provider integration.
The server records an actual separate authenticated reviewer and their decision;
it cannot attest that a model performed a genuine test outside the board.
"""
from __future__ import annotations

import hashlib
import json
import re

from .auth import Auth, AuthError, TOKEN_ID_RE
from .completion import _agent_runner
from .domain import BoardError, _bool, _decode, _id, _iso, _json, _number, _only, _text
from .overview import actor_key
from .oversight import stored_receipts
from .secret_guard import redact_visible

SCHEMA = """
CREATE TABLE IF NOT EXISTS workboard_independent_review_grants (
 project_id TEXT NOT NULL REFERENCES workboard_projects(id) ON DELETE CASCADE,
 credential_id TEXT NOT NULL, granted_at TEXT NOT NULL, granted_by TEXT NOT NULL,
 PRIMARY KEY(project_id,credential_id)
);
"""
MAX_VISIBLE_CREDENTIALS = 1000
DIGEST = re.compile(r"[a-f0-9]{64}\Z")


def is_route(tail):
    return tail == ["review-delegations"] or (len(tail) == 3 and tail[0] == "tasks" and tail[2] == "independent-review")


def validate_replay_key(c, key):
    """Reject known secret metadata before the outer durable replay fence."""
    if redact_visible(key, stored_receipts(c)) != key:
        raise AuthError(400, "Independent review idempotency keys must not contain credentials or lease receipts")


def _credential(value):
    if not isinstance(value, str) or not TOKEN_ID_RE.fullmatch(value):
        raise BoardError(400, "Use an exact non-secret credential ID")
    return value


def _eligible(c, project, credential):
    row = c.execute("SELECT * FROM auth_tokens WHERE id=? AND project=? AND role='agent' AND revoked_at IS NULL",
                    (credential, project)).fetchone()
    if row is None:
        return None
    try:
        principal = Auth.principal_for_row(c, row)
    except AuthError:
        return None
    # A personal contributor sign-in is not a machine delegation. Separate
    # legacy scoped agent tokens and paired runner credentials are permitted.
    if principal.get("credential_kind") == "human":
        return None
    return principal


def _granted(c, project, credential):
    return c.execute("SELECT 1 FROM workboard_independent_review_grants WHERE project_id=? AND credential_id=?",
                     (project, credential)).fetchone() is not None


def _self_allowed(board, c, project, principal):
    return (board._role(principal) == "agent" and isinstance(principal.get("id"), str)
            and TOKEN_ID_RE.fullmatch(principal["id"]) is not None
            and _granted(c, project, principal["id"])
            and _eligible(c, project, principal["id"]) is not None)


def _view(board, c, project, principal):
    role = board._role(principal)
    if role == "agent":
        return {"can_manage": False, "can_review": _self_allowed(board, c, project, principal)}
    board._permit(principal, "admin", "owner")
    # Explicit Settings/CLI read only. Include persisted inactive grants for
    # revocation; non-managers never receive any other credential metadata.
    rows = c.execute("""SELECT id,name FROM auth_tokens WHERE project=? AND role='agent' AND revoked_at IS NULL
        ORDER BY id LIMIT ?""", (project, MAX_VISIBLE_CREDENTIALS + 1)).fetchall()
    receipts = stored_receipts(c)
    current = {}
    for row in rows[:MAX_VISIBLE_CREDENTIALS]:
        principal_ = _eligible(c, project, row["id"])
        if principal_ is not None:
            current[row["id"]] = {"credential_id": row["id"], "label": redact_visible(row["name"], receipts),
                                   "kind": principal_.get("credential_kind") or "legacy", "eligible": True,
                                   "enabled": _granted(c, project, row["id"])}
    for row in c.execute("SELECT credential_id,granted_at FROM workboard_independent_review_grants WHERE project_id=? ORDER BY credential_id",
                         (project,)):
        if row["credential_id"] not in current:
            current[row["credential_id"]] = {"credential_id": row["credential_id"], "label": "No longer listed",
                                              "kind": "unknown", "eligible": _eligible(c, project, row["credential_id"]) is not None,
                                              "enabled": True}
        current[row["credential_id"]]["granted_at"] = row["granted_at"]
    return {"can_manage": True, "can_review": False, "credentials": list(current.values()),
            "eligible_list_truncated": len(rows) > MAX_VISIBLE_CREDENTIALS}


def _set_grant(board, c, project, body, principal):
    board._permit(principal, "admin", "owner")
    _only(body, {"credential_id", "enabled"})
    credential = _credential(body.get("credential_id"))
    enable = _bool(body.get("enabled"), "enabled")
    prior = _granted(c, project, credential)
    if enable:
        if _eligible(c, project, credential) is None:
            raise BoardError(403, "Only an active scoped non-human agent credential in this project may be delegated review")
        if not prior:
            count = c.execute("SELECT COUNT(*) FROM workboard_independent_review_grants WHERE project_id=?", (project,)).fetchone()[0]
            if count >= MAX_VISIBLE_CREDENTIALS:
                raise BoardError(409, "Independent reviewer delegation limit reached")
            c.execute("INSERT INTO workboard_independent_review_grants VALUES(?,?,?,?)",
                      (project, credential, _iso(), board._principal_id(principal)))
    elif prior:
        c.execute("DELETE FROM workboard_independent_review_grants WHERE project_id=? AND credential_id=?", (project, credential))
    if prior != enable:
        board._event(c, project, None, "independent_review_delegation_changed", principal,
                     {"reviewer_key": actor_key(project, credential), "enabled": enable})
    return {"credential_id": credential, "enabled": enable}


def _review_reference(board, c, project, task_id, principal):
    if not _self_allowed(board, c, project, principal):
        raise BoardError(403, "This credential has no independent review delegation")
    row = board._task(c, project, task_id)
    if row["status"] != "review" or row["owner_hold"] or any(row[k] is not None for k in ("lease_id", "agent_id", "worker", "lease_expires", "heartbeat")):
        raise BoardError(409, "Only an ordinary submitted Review task without a hold or active lease is eligible")
    if c.execute("SELECT 1 FROM workboard_workflow_steps WHERE project_id=? AND task_id=?", (project, task_id)).fetchone():
        raise BoardError(409, "Workflow steps and owner gates keep their original decision policy")
    # Every current dependency must be Done. Read state without expiring unrelated claims.
    deps = _decode(row["depends_on"], [])
    for dep in deps:
        status = c.execute("SELECT status FROM workboard_tasks WHERE project_id=? AND id=?", (project, dep)).fetchone()
        if status is None or status["status"] != "done":
            raise BoardError(409, "An independent review cannot bypass an unfinished prerequisite")
    latest = c.execute("""SELECT id,type,actor_id,actor,at,details FROM workboard_events WHERE project_id=? AND task_id=? AND type IN
        ('submitted','approved','completed_direct','rework_requested','claimed','released','lease_revoked','lease_expired',
         'workflow_step_reopened','workflow_gate_approved','workflow_gate_rework','task_created','task_edited','task_done','task_rework','task_playtest')
        ORDER BY id DESC LIMIT 1""", (project, task_id)).fetchone()
    evidence = _decode(row["review_evidence"], None)
    if (latest is None or latest["type"] != "submitted" or not isinstance(evidence, dict) or "decision" in evidence
            or evidence.get("review_kind") != "review" or evidence.get("submitted_at") != latest["at"]
            or evidence.get("submitted_by") != latest["actor"] or _decode(latest["details"], None) != evidence):
        raise BoardError(409, "No matching native review submission; ordinary review or resubmit is required")
    submitter = latest["actor_id"]
    if (not isinstance(submitter, str) or not TOKEN_ID_RE.fullmatch(submitter) or
            c.execute("SELECT 1 FROM auth_tokens WHERE id=?", (submitter,)).fetchone() is None):
        raise BoardError(409, "Native submitter identity is unavailable")
    if submitter == board._principal_id(principal):
        raise BoardError(403, "Cannot independently review your own submission")
    # The current reviewer is a distinct non-human credential. Paired machine
    # identities remain distinct as in workflow identity semantics; do not claim
    # physical model/person separation merely because tokens differ.
    fields = {k: row[k] for k in ("title", "description", "kind", "feature", "priority", "model_hint")}
    requirement_row = c.execute("SELECT requirements FROM workboard_requirements WHERE project_id=? AND task_id=?",
                                (project, task_id)).fetchone()
    fields.update(depends_on=deps, touches=_decode(row["touches"], []),
                  requirements=_decode(requirement_row["requirements"], {}) if requirement_row else {})
    payload = {"project": project, "task_id": task_id, "submission_id": latest["id"], "criteria": fields, "evidence": evidence}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                       separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    reference = {"task_id": task_id, "submission_id": latest["id"], "review_digest": digest,
                 "commit_sha": evidence.get("commit_sha", ""), "submitted_at": evidence.get("submitted_at"),
                 "submitter_key": actor_key(project, submitter)}
    return row, evidence, reference


def _decide(board, c, project, task_id, body, principal, now):
    _only(body, {"decision", "expected_submission_id", "expected_review_digest", "note", "runner_id"})
    decision = body.get("decision")
    if decision not in ("approve", "rework"):
        raise BoardError(400, "Choose approve or rework")
    expected_id = _number(body.get("expected_submission_id"), "expected_submission_id", 1, 999999999999)
    expected_digest = body.get("expected_review_digest")
    if not isinstance(expected_digest, str) or not DIGEST.fullmatch(expected_digest):
        raise BoardError(400, "Use the exact current review digest")
    row, evidence, reference = _review_reference(board, c, project, task_id, principal)
    runner_id = body.get("runner_id")
    if runner_id is not None and (not isinstance(runner_id, str) or not re.fullmatch(r"runner_[a-f0-9]{32}", runner_id)):
        raise BoardError(400, "Use the exact registered reviewer runner ID")
    _agent_runner(board, c, project, principal, runner_id, now)
    if expected_id != reference["submission_id"] or expected_digest != reference["review_digest"]:
        raise BoardError(409, "Submission changed; inspect the exact current reference before another decision")
    note = _text(body.get("note", ""), "note", maximum=8000, required=decision == "rework")
    if redact_visible(note, stored_receipts(c)) != note:
        raise BoardError(400, "Review notes must not contain credentials or lease receipts")
    at = _iso(now)
    status = "done" if decision == "approve" else "ready"
    record = {"status": "approved" if decision == "approve" else "rework",
              "reviewer": board._principal_name(principal), "note": note, "at": at,
              "method": "delegated_agent_review", "reviewer_key": actor_key(project, board._principal_id(principal)),
              "submission_id": expected_id, "review_digest": expected_digest}
    evidence["decision"] = record
    c.execute("UPDATE workboard_tasks SET status=?,review_evidence=?,updated_at=? WHERE project_id=? AND id=?",
              (status, _json(evidence), at, project, task_id))
    if note:
        board._comment(c, project, task_id, principal, note)
    event = "approved" if decision == "approve" else "rework_requested"
    board._event(c, project, task_id, event, principal, {"note": note, "method": "delegated_agent_review",
                    "submission_id": expected_id, "review_digest": expected_digest}, at)
    return {**reference, "status": status, "decision": redact_visible(record, stored_receipts(c))}


def handle(board, c, method, project, tail, query, body, principal, now):
    if query:
        raise BoardError(400, "Independent review routes do not accept query parameters")
    if tail == ["review-delegations"]:
        if method == "GET":
            return _view(board, c, project, principal)
        if method == "PATCH":
            return _set_grant(board, c, project, body, principal)
        raise BoardError(405, "Method not allowed")
    task_id = _id(tail[1])
    if method == "GET":
        return _review_reference(board, c, project, task_id, principal)[2]
    if method == "POST":
        return _decide(board, c, project, task_id, body, principal, now)
    raise BoardError(405, "Method not allowed")
