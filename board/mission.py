"""Compact observed execution metadata, never model transcripts or commands."""
from __future__ import annotations

import hashlib
import json
import re

from . import oversight
from .domain import BoardError, _iso, _json, _only
from .overview import actor_key, timestamp

SCHEMA = """
CREATE TABLE IF NOT EXISTS workboard_execution_reports(
 project_id TEXT NOT NULL REFERENCES workboard_projects(id) ON DELETE CASCADE,
 actor_id TEXT NOT NULL, report_id TEXT NOT NULL, task_id TEXT NOT NULL,
 fingerprint TEXT NOT NULL, receipt_digest TEXT NOT NULL,
 event_id INTEGER NOT NULL UNIQUE REFERENCES workboard_events(id) ON DELETE CASCADE,
 received REAL NOT NULL, batches TEXT NOT NULL,
 PRIMARY KEY(project_id,actor_id,report_id));
CREATE INDEX IF NOT EXISTS workboard_execution_time ON workboard_execution_reports(project_id,received);
CREATE INDEX IF NOT EXISTS workboard_execution_actor_time ON workboard_execution_reports(project_id,actor_id,received);
CREATE INDEX IF NOT EXISTS workboard_mission_type ON workboard_events(project_id,type,id);
CREATE INDEX IF NOT EXISTS workboard_mission_worker ON workboard_workers(project_id,last_seen);
CREATE INDEX IF NOT EXISTS workboard_mission_lease_actor ON workboard_tasks(project_id,agent_id,lease_expires) WHERE status='in_progress';
"""
ACTIONS = ("inspect","edit","build","test","commit","review","render","package","workflow")
OUTCOMES = ("started","finished","passed","failed","blocked","skipped","completed","cancelled","stopped")
GROUPS = {
    **dict.fromkeys(("claimed","checkpoint","released","lease_revoked","lease_expired","submitted","completed_direct","task_created","task_edited"),"work"),
    **dict.fromkeys(("approved","rework_requested","workflow_gate_approved","workflow_gate_rework"),"review"),
    **dict.fromkeys(("evidence_reported","git_delivery_recorded","overview_evidence_pinned"),"evidence"),
    "usage_reported":"usage","execution_reported":"execution","task_message_posted":"communication",
}
_UUID = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}\Z")
TTL = 7*86400
MAX_DAILY = 512
MAX_PROJECT = 8192
MAX_READ = 80


def report(board,c,project,task,body,principal,now):
    board._permit(principal,"agent","owner","admin")
    _only(body,{"report_id","lease_id","runner_id","steps"})
    rid=body.get("report_id")
    if not isinstance(rid,str) or not _UUID.fullmatch(rid):
        raise BoardError(400,"report_id must be a nonsecret lowercase UUIDv4")
    steps=body.get("steps")
    if not isinstance(steps,list) or not 1<=len(steps)<=12:
        raise BoardError(400,"Provide one to twelve coalesced counters")
    counters={}
    for step in steps:
        if not isinstance(step,dict) or set(step)!={"action","outcome","count"}:
            raise BoardError(400,"Only action, outcome and count are accepted")
        a,o,n=step["action"],step["outcome"],step["count"]
        if a not in ACTIONS or o not in OUTCOMES or type(n) is not int or not 1<=n<=1000:
            raise BoardError(400,"Invalid action, outcome or count")
        if (a,o) in counters:
            raise BoardError(400,"Combine repeated action/outcome counters locally")
        counters[a,o]=n
    data=[{"action":a,"outcome":o,"count":n} for (a,o),n in sorted(counters.items())]
    identity=board._principal_id(principal)
    receipt=body.get("lease_id")
    if not isinstance(receipt,str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}",receipt):
        raise BoardError(400,"Valid lease proof required")
    runner=body.get("runner_id")
    if runner is not None:board._runner_id(runner)
    digest=board._lease_digest(receipt)
    fingerprint=hashlib.sha256(_json([task,runner,data]).encode()).hexdigest()
    prev=c.execute("SELECT event_id,fingerprint,receipt_digest FROM workboard_execution_reports WHERE project_id=? AND actor_id=? AND report_id=? AND received>=?",(project,identity,rid,now-TTL)).fetchone()
    if prev:
        if (prev["fingerprint"],prev["receipt_digest"])!=(fingerprint,digest):
            raise BoardError(409,"Report ID already used for a different fenced batch")
        return {"event_id":prev["event_id"],"replayed":True}
    row=board._task(c,project,task)
    board._assert_lease(row,body,principal,now)
    board._assert_runner_claim(c,project,row,runner)
    # Lazy deletion only in the reporting caller's own project. Tiny audit
    # pointers follow the board audit lifecycle; granular steps do not.
    c.execute("DELETE FROM workboard_execution_reports WHERE project_id=? AND received<?",(project,now-TTL))
    n,last=c.execute("SELECT count(*),max(received) FROM workboard_execution_reports WHERE project_id=? AND actor_id=? AND received>?",(project,identity,now-86400)).fetchone()
    if last is not None and now-last<5 or n>=MAX_DAILY:
        raise BoardError(429,"Coalesce locally; reporter allowance is one batch per five seconds and 512 per rolling day")
    if c.execute("SELECT count(*) FROM workboard_execution_reports WHERE project_id=?",(project,)).fetchone()[0]>=MAX_PROJECT:
        raise BoardError(429,"Execution detail capacity reached for this project")
    board._event(c,project,task,"execution_reported",principal,{},_iso(now))
    eid=c.execute("SELECT last_insert_rowid()").fetchone()[0]
    c.execute("INSERT INTO workboard_execution_reports VALUES(?,?,?,?,?,?,?,?,?)",(project,identity,rid,task,fingerprint,digest,eid,now,_json(data)))
    return {"event_id":eid,"replayed":False}


def visible_steps(raw):
    # Old/corrupt/imported databases are not trusted as presentation sources.
    if not isinstance(raw,str) or len(raw)>1500:return []
    try:stored=json.loads(raw)
    except (ValueError,TypeError):return []
    if not isinstance(stored,list) or not 1<=len(stored)<=12:return []
    out=[]
    for step in stored:
        if not isinstance(step,dict) or set(step)!={"action","outcome","count"}:return []
        a,o,n=step["action"],step["outcome"],step["count"]
        if a not in ACTIONS or o not in OUTCOMES or type(n) is not int or not 1<=n<=1000:return []
        out.append({"action":a,"outcome":o,"count":n})
    return out


def safe_task(value):
    return value if isinstance(value,str) and re.fullmatch(r"T-[1-9][0-9]{0,11}",value) else None


def safe_name(label,key):
    # Do not project audit payloads, machine paths or arbitrary imported text.
    if not isinstance(label,str) or not re.fullmatch(r"[\w .-]{1,32}",label) or oversight.public_value(label,())!=label:
        return "Actor "+key[:6]
    return label


def snapshot(c,project,query,now):
    if set(query)-{"before"} or ("before" in query and (len(query["before"])!=1 or not re.fullmatch(r"[1-9][0-9]{0,11}",query["before"][0]))):
        raise BoardError(400,"Invalid timeline cursor")
    latest=c.execute("SELECT coalesce(max(id),0) FROM workboard_events WHERE project_id=?",(project,)).fetchone()[0]
    before=int(query["before"][0]) if "before" in query else latest+1
    # Fixed number of bounded index seeks; chatty lease renewals never bury
    # or force scans for real work. Lifetime history is paged by event ID.
    candidates=[]
    for typ in GROUPS:
        candidates.extend(c.execute("""SELECT id,type,task_id,actor_id,actor,at FROM workboard_events
                     WHERE project_id=? AND type=? AND id<? ORDER BY id DESC LIMIT ?""",(project,typ,before,MAX_READ+1)))
    candidates.sort(key=lambda r:r["id"],reverse=True)
    records=[]
    for r in candidates[:MAX_READ]:
        key=actor_key(project,r["actor_id"])
        out={"id":r["id"],"type":r["type"],"group":GROUPS[r["type"]],"at":r["at"] if timestamp(r["at"]) is not None else None,
             "task_id":safe_task(r["task_id"]),"actor_key":key,"actor":safe_name(r["actor"],key)}
        if r["type"]=="execution_reported":
            details=c.execute("""SELECT batches FROM workboard_execution_reports WHERE project_id=? AND event_id=? AND received>=?""",(project,r["id"],now-TTL)).fetchone()
            out["steps"]=visible_steps(details["batches"]) if details else []
        if r["type"]=="evidence_reported":
            record=c.execute("""SELECT s.record FROM workboard_events e JOIN workboard_structured_evidence s ON s.project_id=e.project_id AND s.actor_id=e.actor_id AND s.task_id=e.task_id AND s.evidence_id=CASE WHEN json_valid(e.details) THEN json_extract(e.details,'$.id') END WHERE e.project_id=? AND e.id=?""",(project,r["id"])).fetchone()
            if record:
                try:d=json.loads(record[0])
                except (ValueError,TypeError):d=None
                if isinstance(d,dict) and d.get("kind") in ("test","commit","pr","artifact","summary"):
                    out["evidence_kind"]=d["kind"]
                    if d["kind"]=="test":out["tests"]={k:d[k] for k in ("passed","failed","skipped") if type(d.get(k)) is int and 0<=d[k]<=1000000}
        records.append(out)
    workers=[]
    for r in c.execute("""SELECT w.id,w.name,w.last_seen,r.last_seen AS runner_seen,r.kind AS runner_kind
               FROM workboard_workers w LEFT JOIN workboard_runners r ON r.project_id=w.project_id AND r.credential_id=w.id
               WHERE w.project_id=? ORDER BY w.last_seen DESC LIMIT 50""",(project,)):
        key=actor_key(project,r["id"])
        leases=[{"task_id":safe_task(q["id"]),"expires":_iso(q["lease_expires"]),"fresh":q["lease_expires"]>now} for q in c.execute("""SELECT id,lease_expires FROM workboard_tasks WHERE project_id=? AND agent_id=? AND status='in_progress' ORDER BY lease_expires DESC LIMIT 8""",(project,r["id"]))]
        workers.append({"tasks":leases,"key":key,"label":safe_name(r["name"],key),"last_board_contact":_iso(r["last_seen"]),
              "runner_kind":r["runner_kind"],"last_runner_heartbeat":_iso(r["runner_seen"]) if r["runner_seen"] is not None else None})
    return {"as_of":_iso(now),"cursor":latest,"events":records,"workers":workers,
            "next_before":records[-1]["id"] if len(candidates)>MAX_READ else None}
