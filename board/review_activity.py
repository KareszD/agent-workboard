"""Read-only review queue and task activity timeline.

Neither view reaps leases, touches worker presence or writes any row. Board
text stays untrusted: recognizable credentials and live lease receipts are
redacted from both projections; stored rows and other endpoints are unchanged.
"""
from __future__ import annotations

import re
import time
import unicodedata

from . import oversight
from .collaboration import TYPES as MESSAGE_TYPES
from .domain import BoardError, _ROUTE_MODES, _decode, _id, _number, _q
from .secret_guard import redact_visible
from .workflows import projected_rows

_REVIEW_STATUSES = ("review", "playtest")
# Telemetry, not lifecycle: these would flood a human timeline.
_HIDDEN = ("heartbeat", "execution_reported")
_SUMMARY_LIMIT = 200
_ACTOR_LIMIT = 80
_EDIT_FIELDS = ("title", "description", "priority", "status", "kind", "feature",
                "model_hint", "owner_hold", "touches", "depends_on")
_IDENTIFIER = re.compile(r"(?i)(?:tok|runner|member|pair|msg)_[a-f0-9]{8}")
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)\Z")
_TYPE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_SUMMARIES = {
    "task_created": "Task created", "task_edited": "Task edited", "claimed": "Claimed",
    "checkpoint": "Checkpoint saved", "released": "Released", "submitted": "Submitted for review",
    "approved": "Approved", "completed_direct": "Marked Done without review", "rework_requested": "Requested rework", "lease_revoked": "Lease revoked",
    "lease_expired": "Lease expired", "commented": "Comment added",
    "task_message_posted": "Message posted", "task_routing_changed": "Routing changed",
    "task_requester_adopted": "Requester adopted", "requirements_changed": "Requirements changed",
    "workflow_gate_approved": "Workflow gate approved",
    "workflow_gate_rework": "Workflow gate requested rework",
    "workflow_step_reopened": "Workflow step reopened", "git_link_changed": "Git link changed",
    "consultation_recorded": "Consultation recorded", "evidence_reported": "Evidence reported",
    "usage_reported": "Usage reported", "overview_evidence_pinned": "Overview evidence pinned",
    "overview_evidence_unpinned": "Overview evidence unpinned",
}


def _plain(value, receipts) -> str:
    """One redacted line. Redaction precedes any truncation by the caller."""
    if not isinstance(value, str):
        return ""
    # Drop invisible format characters first so they cannot split a credential.
    value = "".join("" if unicodedata.category(ch) == "Cf" else
                    " " if unicodedata.category(ch).startswith("C") else ch for ch in value)
    return redact_visible(" ".join(value.split()), receipts)


def _bounded(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit - 1].rstrip() + "…"


def _actor(value, receipts) -> str:
    name = _plain(value, receipts)
    if not name or "[REDACTED]" in name or _IDENTIFIER.match(name):
        return "Unknown"
    return _bounded(name, _ACTOR_LIMIT)


def _summary(kind: str, details: dict, receipts) -> str:
    text = _SUMMARIES.get(kind, "Task activity")
    if kind == "submitted" and details.get("review_kind") == "playtest":
        text = "Submitted for playtest"
    elif kind == "released":
        if details.get("status") == "blocked":
            text = "Released as blocked"
        note = _plain(details.get("note"), receipts)
        if note:
            text += ": " + note
    elif kind == "task_edited" and isinstance(details.get("fields"), list):
        names = [name for name in _EDIT_FIELDS if name in details["fields"]]
        if names == ["owner_hold"]:
            text = "Owner hold changed"
        elif names:
            text += ": " + ", ".join(name.replace("_", " ") for name in names)
    elif kind == "task_routing_changed" and details.get("mode") in (*_ROUTE_MODES, "inherit"):
        text = "Routing set to " + details["mode"]
    elif kind == "task_message_posted" and details.get("message_type") in MESSAGE_TYPES:
        text += f" ({details['message_type']})"
    return _bounded(text, _SUMMARY_LIMIT)


def _submitted_order(row) -> tuple[str, int]:
    evidence = _decode(row["review_evidence"], None)
    at = evidence.get("submitted_at") if isinstance(evidence, dict) else None
    return (at if isinstance(at, str) and at else row["updated_at"]), row["sequence"]


def _review_queue(board, c, project: str, query: dict, principal: dict, now: float) -> dict:
    limit = _number(_q(query, "limit", "50"), "limit", 1, 100)
    offset = _number(_q(query, "offset", "0"), "offset", 0, 1000000)
    rows = projected_rows(board, c, project, now)
    waiting = sorted((r for r in rows if r["status"] in _REVIEW_STATUSES), key=_submitted_order)
    route_ctx = board._route_context(c, project, principal, now)
    receipts = oversight.stored_receipts(c)
    tasks = [redact_visible(board._task_view(c, r, rows, route_ctx=route_ctx), receipts)
             for r in waiting[offset:offset + limit]]
    return {"project": project, "tasks": tasks, "total": len(waiting)}


def _task_activity(board, c, project: str, task_id: str, query: dict) -> dict:
    limit = _number(_q(query, "limit", "50"), "limit", 1, 100)
    task_id = board._task(c, project, _id(task_id))["id"]
    rows = c.execute(
        """SELECT id,type,actor,at,details FROM workboard_events
           WHERE project_id=? AND task_id=? AND type NOT IN (?,?) ORDER BY id DESC LIMIT ?""",
        (project, task_id, *_HIDDEN, limit),
    ).fetchall()
    receipts = oversight.stored_receipts(c)
    events = []
    for row in rows:
        kind = row["type"] if _TYPE.fullmatch(row["type"]) else "other"
        details = _decode(row["details"], {})
        events.append({
            "id": row["id"], "type": kind, "actor": _actor(row["actor"], receipts),
            "at": row["at"] if _TIME.fullmatch(row["at"]) else None,
            "summary": _summary(kind, details if isinstance(details, dict) else {}, receipts),
        })
    return {"project": project, "task_id": task_id, "events": events}


def handle(board, method: str, project: str, tail: list[str], query: dict, principal: dict) -> dict:
    """Routes /projects/{project}/review and .../tasks/{task}/activity."""
    if method != "GET":
        raise BoardError(405, "method not allowed")
    c = board._connect()
    try:
        c.execute("PRAGMA query_only=ON")
        c.execute("BEGIN")
        board._project(c, project)
        principal = board._fresh_member_principal(c, principal)
        board._scope(principal, project)
        board._permit(principal, "admin", "owner", "agent", "viewer")
        if tail == ["review"]:
            return _review_queue(board, c, project, query, principal, time.time())
        return _task_activity(board, c, project, tail[1], query)
    finally:
        c.close()
