"""Bounded, report-only flow indicators for one authorized project.

The caller authenticates the project and supplies a consistent read transaction.
No provider, lease, or task mutations; only aggregates leave this function.
"""
from collections import defaultdict
from datetime import datetime, timezone
import json
import math
import re
import sqlite3
import statistics
import time

from .domain import BoardError, _iso
from .oversight import _PROVIDERS, _TIERS
from .overview import actor_key

MAX_EVENTS = 250000
MAX_TASKS = 50000
MAX_REPORTS = 20000
MAX_ACTOR_ROWS = 100
MAX_ACTOR_ANALYSIS = 10000
ANALYSIS_SECONDS = 3.0
HOURS = 24
LEGACY = ("task_playtest", "task_done", "task_rework", "run_receipt")
UTC_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z\Z")
TYPES = ("task_created", "task_edited", "claimed", "heartbeat", "released",
         "lease_revoked", "lease_expired", "submitted", "approved", "completed_direct", "rework_requested",
         "workflow_step_reopened", "workflow_gate_approved", "workflow_gate_rework",
         "usage_reported") + LEGACY


def _limit(deadline):
    if time.monotonic() > deadline:
        raise BoardError(503, "Flow metrics exceeded the analysis time budget; no partial totals returned")


def _rows(c, sql, args, limit, deadline):
    for i, row in enumerate(c.execute(sql, args)):
        if i >= limit:
            raise BoardError(503, "Flow metrics exceeded the safe analysis capacity; no partial totals returned")
        if i % 128 == 0:
            _limit(deadline)
        yield row


def _ts(value):
    try:
        if not isinstance(value, str) or not UTC_TIMESTAMP.fullmatch(value):
            return None
        t = datetime.fromisoformat(value[:-1] + "+00:00").timestamp()
        return t if math.isfinite(t) else None
    except (ValueError, OverflowError, OSError):
        return None


def _day(now):
    return datetime.fromtimestamp(now, timezone.utc).date().isoformat()


def _latency(values):
    return {"median_seconds": round(statistics.median(values), 3) if values else None,
            "samples": len(values)}


def _usage_summary(rows):
    costs = [r["reported_usd_micros"] for r in rows if r["reported_usd_micros"] is not None]
    return {"reports": len(rows),
            "input_tokens": sum(r["input_tokens"] for r in rows) if rows else None,
            "output_tokens": sum(r["output_tokens"] for r in rows) if rows else None,
            "known_usd_micros": sum(costs) if costs else None,
            "priced_reports": len(costs), "unpriced_reports": len(rows) - len(costs)}


def _good_report(r):
    return (r["provider"] in _PROVIDERS and r["model_tier"] in _TIERS
            and isinstance(r["actor_id"], str) and bool(r["actor_id"])
            and isinstance(r["report_id"], str) and bool(r["report_id"])
            and all(type(r[k]) is int and 0 <= r[k] <= 10**9
                    for k in ("input_tokens", "output_tokens"))
            and (r["reported_usd_micros"] is None or
                 type(r["reported_usd_micros"]) is int and 0 <= r["reported_usd_micros"] <= 10**9))


def _actor_result(project, actors, deadline):
    """Project-specific pseudonyms only; names already live in the scoped timeline.

    This is an optional presentation of the same measured counters. A pathological
    number of actors can withhold the breakdown without suppressing or truncating
    the existing exact project totals. The normal row cap is explicit.
    """
    if actors is None:
        return {"available": False, "actor_count": None, "omitted_actors": None,
                "rows": [], "reason": "capacity"}
    ordered = sorted(actors.items(), key=lambda item: (-item[1]["last"], item[0]))
    rows = []
    for actor, a in ordered[:MAX_ACTOR_ROWS]:
        _limit(deadline)
        rows.append({"actor_key": actor_key(project, actor), "last_at": _iso(a["last"]),
                     "throughput": a["throughput"],
                     "latency": {"claim_to_submit": _latency(a["work"]),
                                 "submit_to_decision": _latency(a["review"])},
                     "usage": {**_usage_summary(a["reports"]),
                               "coverage": {"submitted_attempts": a["throughput"]["submitted_attempts"],
                                            "with_report": a["covered"]}}})
    return {"available": True, "actor_count": len(actors),
            "omitted_actors": len(actors) - len(rows), "rows": rows}


def snapshot(c, project, now):
    """Return exact bounded aggregates, or raise 503 rather than truncate.

    Window is rolling UTC [now-24h, now], based on closing event timestamps.
    Counts are native observed attempts, not distinct cards or imported labels.
    Current queue ages require attributable native transitions; status edits
    omit the new state, so cannot prove entry time. Ready status is not a
    promise a task is claimable. Billing is incomplete, self-reported only.
    """
    deadline = time.monotonic() + ANALYSIS_SECONDS
    c.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
    try:
        return _snapshot(c, project, now, deadline)
    except sqlite3.OperationalError as error:
        if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
            raise BoardError(503, "Flow metrics exceeded the analysis time budget; no partial totals returned") from None
        raise
    finally:
        c.set_progress_handler(None, 0)


def _snapshot(c, project, now, deadline):
    start = now - HOURS * 3600
    tasks = {r["id"]: r for r in _rows(c, """SELECT id,status,created_at,agent_id,lease_expires,heartbeat
             FROM workboard_tasks WHERE project_id=?""", (project,), MAX_TASKS, deadline)}
    quality = {"excluded_events": 0, "excluded_reports": 0}
    actors = {}

    def actor_row(actor, at):
        nonlocal actors
        if actors is None:
            return None
        if actor not in actors:
            if len(actors) >= MAX_ACTOR_ANALYSIS:
                # Explicitly unavailable, never a partial actor total. The exact
                # project aggregate continues along its original bounded path.
                actors = None
                return None
            actors[actor] = {"last": at, "throughput": dict.fromkeys((
                "submitted_attempts", "approved_attempts", "rework_attempts", "direct_completions"), 0),
                "work": [], "review": [], "reports": [], "covered": 0}
        a = actors[actor]
        a["last"] = max(a["last"], at)
        return a

    # Day is UTC and indexed. At is validated separately (including on the
    # boundary days); no pricing inference or arbitrary provider labels.
    reports = {}
    groups = defaultdict(list)
    for r in _rows(c, """SELECT task_id,actor_id,report_id,day,at,input_tokens,output_tokens,
             reported_usd_micros,provider,model_tier FROM workboard_usage_reports
             WHERE project_id=? AND day BETWEEN ? AND ?""", (project, _day(start), _day(now)), MAX_REPORTS, deadline):
        ts = _ts(r["at"])
        if ts is None or _day(ts) != r["day"] or not _good_report(r) or r["task_id"] not in tasks:
            quality["excluded_reports"] += 1
            continue
        if start <= ts <= now:
            reports[(r["actor_id"], r["report_id"])] = r
            groups[(r["provider"], r["model_tier"])].append(r)
            a = actor_row(r["actor_id"], ts)
            if a is not None:
                a["reports"].append(r)
    # Process event IDs in insertion order, not timestamp sort. Same-ms
    # events have a deterministic order, and a clock reversal invalidates
    # attribution rather than producing a negative duration. Earlier claims
    # are included so that long attempts closing in the window count.
    claims = {}
    pending = {}
    entry = {}
    last_time = {}
    counts = dict.fromkeys(("submitted_attempts", "approved_attempts", "rework_attempts",
                            "workflow_gate_approvals", "workflow_gate_reworks", "direct_completions"), 0)
    work_times, review_times = [], []
    covered = 0
    consumed_reports = set()
    gate_decisions = set()

    def invalidate(tid):
        claims.pop(tid, None)
        pending.pop(tid, None)
        entry.pop(tid, None)

    sql = """SELECT task_id,type,actor_id,at,CASE WHEN length(details)<=131072 THEN details END AS details
             FROM workboard_events WHERE project_id=? AND type IN (%s) ORDER BY id""" % ",".join("?" * len(TYPES))
    for e in _rows(c, sql, (project, *TYPES), MAX_EVENTS, deadline):
        tid, typ, actor, ts = e["task_id"], e["type"], e["actor_id"], _ts(e["at"])
        if tid not in tasks:
            quality["excluded_events"] += 1
            continue
        try:
            d = json.loads(e["details"])
        except (ValueError, TypeError, RecursionError):
            d = None
        if (not isinstance(d, dict) or d.get("legacy_import") or typ in LEGACY or
                not isinstance(actor, str) or not actor or
                ts is None or ts > now or ts < last_time.get(tid, -math.inf)):
            invalidate(tid)
            quality["excluded_events"] += 1
            continue
        last_time[tid] = ts
        recent = ts >= start
        # All mutations to observed state either prove a new entry timestamp
        # or deliberately invalidate it. Non-state edits retain the age.
        if typ == "task_created":
            invalidate(tid)
            if tasks[tid]["created_at"] == e["at"] and "title" in d and "priority" in d:
                # Native creation allows either ready or blocked. Current
                # status can disambiguate if no later transition occurs.
                entry[tid] = ("initial", ts)
            else:
                quality["excluded_events"] += 1
        elif typ == "task_edited":
            if not isinstance(d.get("fields"), list) or "status" in d["fields"]:
                invalidate(tid)
            # Native user edits are legal only in ready/blocked states.
            elif tid in claims or tid in pending:
                invalidate(tid)
                quality["excluded_events"] += 1
        elif typ == "claimed":
            invalidate(tid)
            expiration = _ts(d.get("lease_expires"))
            if expiration is not None and expiration > ts:
                claims[tid] = {"actor": actor, "at": ts, "expires": expiration, "reported": False}
                entry[tid] = ("active", ts)
            else:
                quality["excluded_events"] += 1
        elif typ == "heartbeat":
            claim = claims.get(tid)
            expiration = _ts(d.get("lease_expires"))
            if claim and claim["actor"] == actor and ts <= claim["expires"] and expiration is not None and expiration > ts:
                claim["expires"] = expiration
            else:
                invalidate(tid)
                quality["excluded_events"] += 1
        elif typ == "usage_reported":
            claim = claims.get(tid)
            rid = d.get("id")
            report = reports.get((actor, rid)) if isinstance(rid, str) else None
            if claim and claim["actor"] == actor and ts <= claim["expires"] and report is not None and report["task_id"] == tid and report["at"] == e["at"]:
                key = (actor, rid)
                if key not in consumed_reports:
                    claim["reported"] = True
                    consumed_reports.add(key)
        elif typ == "submitted":
            claim = claims.get(tid)
            invalidate(tid)
            kind = d.get("review_kind")
            if (claim and claim["actor"] == actor and ts <= claim["expires"] and
                    kind in ("review", "playtest") and d.get("submitted_at") == e["at"]):
                # Keep the actual submitting actor with the pending attempt.
                # A subsequent human approval is an outcome of this attempt,
                # not another task delivered by the person making the decision.
                pending[tid] = (ts, actor)
                entry[tid] = (kind, ts)
                if recent:
                    counts["submitted_attempts"] += 1
                    duration = ts - claim["at"]
                    work_times.append(duration)
                    covered += int(claim["reported"])
                    a = actor_row(actor, ts)
                    if a is not None:
                        a["throughput"]["submitted_attempts"] += 1
                        a["work"].append(duration)
                        a["covered"] += int(claim["reported"])
            else:
                quality["excluded_events"] += 1
        elif typ in ("approved", "rework_requested"):
            submitted = pending.get(tid)
            invalidate(tid)
            if submitted is not None and isinstance(d.get("note"), str):
                if recent:
                    key = "approved_attempts" if typ == "approved" else "rework_attempts"
                    counts[key] += 1
                    duration = ts - submitted[0]
                    review_times.append(duration)
                    a = actor_row(submitted[1], ts)
                    if a is not None:
                        a["throughput"][key] += 1
                        a["review"].append(duration)
                if typ == "rework_requested":
                    entry[tid] = ("ready", ts)
            else:
                quality["excluded_events"] += 1
        elif typ == "completed_direct":
            invalidate(tid)
            if d.get("method") in ("owner_marked", "agent_claimed", "agent_project"):
                if recent:
                    counts["direct_completions"] += 1
                    a = actor_row(actor, ts)
                    if a is not None:
                        a["throughput"]["direct_completions"] += 1
            else:
                quality["excluded_events"] += 1
        elif typ in ("released", "lease_revoked", "lease_expired"):
            # State reset invalidates incomplete attempts, never completes one.
            claim = claims.get(tid)
            invalidate(tid)
            status = d.get("status") if typ == "released" else "ready"
            if status in ("ready", "blocked") and claim and (typ != "released" or claim["actor"] == actor):
                entry[tid] = (status, ts)
            else:
                quality["excluded_events"] += 1
        elif typ == "workflow_step_reopened":
            invalidate(tid)
            # Reopen may preserve blocked/ready; age of those states cannot
            # be established from the reset unless previous state was done.
            if d.get("previous_status") == "done" and isinstance(d.get("attempt"), int):
                entry[tid] = ("ready", ts)
        elif typ in ("workflow_gate_approved", "workflow_gate_rework"):
            invalidate(tid)
            attempt = d.get("attempt") if typ.endswith("approved") else d.get("previous_attempt")
            if (isinstance(d.get("run_id"), str) and bool(d["run_id"])
                    and isinstance(d.get("step_key"), str) and bool(d["step_key"])
                    and type(attempt) is int and attempt >= 1):
                gate_key = (tid, d["run_id"], d["step_key"], attempt)
                if gate_key in gate_decisions:
                    quality["excluded_events"] += 1
                    continue
                gate_decisions.add(gate_key)
                if recent:
                    counts["workflow_gate_approvals" if typ.endswith("approved") else "workflow_gate_reworks"] += 1
            else:
                quality["excluded_events"] += 1
    queues = {k: {"count": 0, "attributed_count": 0, "oldest_age_seconds": None}
              for k in ("ready", "blocked", "review", "playtest", "active", "stale")}
    for tid, task in tasks.items():
        key = task["status"]
        if key == "in_progress":
            key = "active" if task["lease_expires"] > now else "stale"
        if key not in queues:
            continue
        q = queues[key]
        q["count"] += 1
        observed = entry.get(tid)
        if not observed:
            continue
        kind, at = observed
        if key in ("active", "stale"):
            claim = claims.get(tid)
            # Compare milliseconds: persisted lease expiry has sub-ms precision,
            # whereas the event is rounded down by the native timestamp writer.
            if (not claim or claim["actor"] != task["agent_id"] or
                    abs(claim["expires"] - task["lease_expires"]) > .0011 or task["heartbeat"] + .0011 < at):
                continue
            valid = kind == "active"
        else:
            valid = kind == key or kind == "initial" and key in ("ready", "blocked")
        if valid:
            age = round(now - at, 3)
            q["attributed_count"] += 1
            if q["oldest_age_seconds"] is None or age > q["oldest_age_seconds"]:
                q["oldest_age_seconds"] = age
    _limit(deadline)
    usage = {"source": "self_reported", **_usage_summary(list(reports.values())),
             "coverage": {"submitted_attempts": counts["submitted_attempts"], "with_report": covered},
             "groups": [{"provider": p, "model_tier": t, **_usage_summary(rows)}
                        for (p, t), rows in sorted(groups.items())]}
    result = {"as_of": _iso(now), "window_start": _iso(start), "window_hours": HOURS,
            "throughput": counts, "latency": {"claim_to_submit": _latency(work_times),
            "submit_to_decision": _latency(review_times)}, "queues": queues, "usage": usage,
            "quality": quality}
    # The existing project aggregate is already complete and within budget.
    # If only the optional presentation exceeds the remaining analysis time,
    # withhold it explicitly rather than failing or returning half a breakdown.
    _limit(deadline)
    try:
        result["by_actor"] = _actor_result(project, actors, deadline)
        _limit(deadline)
    except BoardError as error:
        if error.status != 503:
            raise
        result["by_actor"] = {"available": False, "actor_count": None, "omitted_actors": None,
                              "rows": [], "reason": "time_budget"}
    return result
