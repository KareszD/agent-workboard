"""Read-only project overview, explicit consultation receipts and evidence curation.

An overview never launches providers, claims leases, fetches URLs or reads files.
Legacy event labels are kept separate from verified native submission decisions.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from urllib.parse import urlsplit

from .domain import BoardError, _iso, _id, _only, _text
from . import oversight

SCHEMA = """
CREATE TABLE IF NOT EXISTS workboard_consultations (
 project_id TEXT NOT NULL REFERENCES workboard_projects(id) ON DELETE CASCADE,
 id TEXT NOT NULL, provider TEXT NOT NULL, task_id TEXT NOT NULL,
 successful INTEGER NOT NULL CHECK(successful>=0),
 truncated INTEGER NOT NULL CHECK(truncated>=0),
 failed INTEGER NOT NULL CHECK(failed>=0),
 source TEXT NOT NULL, actor_id TEXT NOT NULL, at TEXT NOT NULL,
 PRIMARY KEY(project_id,id),
 FOREIGN KEY(project_id,task_id) REFERENCES workboard_tasks(project_id,id) ON DELETE RESTRICT
);
CREATE TABLE IF NOT EXISTS workboard_overview_progress (
 project_id TEXT NOT NULL REFERENCES workboard_projects(id) ON DELETE CASCADE,
 id TEXT NOT NULL, task_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('link','attachment')), reference TEXT NOT NULL,
 caption TEXT NOT NULL, actor_id TEXT NOT NULL, at TEXT NOT NULL,
 PRIMARY KEY(project_id,id), UNIQUE(project_id,task_id,kind,reference),
 FOREIGN KEY(project_id,task_id) REFERENCES workboard_tasks(project_id,id) ON DELETE RESTRICT
);
"""

CATEGORIES = ("implementation", "review", "research", "other", "unknown")
KIND_CATEGORY = {
    **dict.fromkeys(("implementation","implement","code","bug","map","ui","infra","art","asset","feature","workflow_implement","workflow_fix"),"implementation"),
    **dict.fromkeys(("review","critic","test","playtest","qa","workflow_test","workflow_critic"),"review"),
    "research":"research", "documentation":"other", "docs":"other", "other":"other",
}
NATIVE = ("submitted","approved","completed_direct","rework_requested","workflow_step_reopened","workflow_gate_approved","workflow_gate_rework","claimed","released","lease_revoked","lease_expired","task_created","task_edited")
LEGACY = ("task_playtest","task_done","task_rework","run_receipt")
MAX_ROWS = 250000
MAX_TASKS = 50000
MAX_ACTORS = 100
MAX_PROGRESS = 24
MAX_CONSULTATIONS = 10000
ANALYSIS_SECONDS = 3.0
RECORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{7,95}\Z")
PROVIDER = re.compile(r"[a-z][a-z0-9-]{0,31}\Z")
ATTACHMENT = re.compile(r"legacy-([1-9][0-9]{0,14})\Z")


def bounded(cursor, limit, label, deadline):
    for i, row in enumerate(cursor):
        if i >= limit or (i%128==0 and time.monotonic()>deadline):
            raise BoardError(503, f"Overview {label} exceeds the safe analysis capacity; no partial totals returned")
        yield row


def timestamp(value):
    try:
        if not isinstance(value, str) or not value.endswith("Z"):
            return None
        return datetime.fromisoformat(value[:-1] + "+00:00").timestamp()
    except (ValueError, OverflowError):
        return None


def category(kind):
    return KIND_CATEGORY.get(str(kind).strip().lower(), "unknown")


def actor_key(project, actor):
    # A stable, project-specific public pseudonym that is not a bearer or
    # credential ID. Different actors with the same name never merge.
    return hashlib.sha256((project+"\0"+actor).encode()).hexdigest()[:16]


def safe_link(value):
    if not isinstance(value,str) or len(value)>1500 or any(ord(x)<33 for x in value) or "\\" in value:
        raise BoardError(400,"Evidence link must be a plain HTTPS URL")
    try:
        u=urlsplit(value)
        if u.scheme!="https" or not u.hostname or not u.netloc or u.username is not None or u.password is not None or u.query or u.fragment or u.port not in (None,443):
            raise ValueError()
        # No local addresses, encoded control/credential components or
        # protocol-relative/obfuscated host; never embed or fetch a link.
        if not re.fullmatch(r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+(?:[A-Za-z]{2,63}|xn--[A-Za-z0-9-]{2,59})",u.hostname,re.I):
            raise ValueError()
        if u.hostname.lower().endswith((".local",".localhost",".internal")) or "%" in u.path:
            raise ValueError()
    except ValueError:
        raise BoardError(400,"Evidence link must be HTTPS without credentials, query, fragment or local address") from None
    return value


def contains_link(value, reference):
    # Evidence accepts JSON lists, strings or objects. Match only an exact
    # string leaf in existing metadata, never a partial match or dict key.
    stack=[value];seen=0
    while stack and seen<4096:
        v=stack.pop();seen+=1
        if isinstance(v,str) and v==reference:return True
        if isinstance(v,list):stack.extend(v)
        elif isinstance(v,dict):stack.extend(v.values())
    return False


def optional_attachment(c, project, task, reference):
    match=ATTACHMENT.fullmatch(reference or "")
    if not match or not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='legacy_attachments'").fetchone():
        return False
    # Optional migration adapter: do not expose filename, path, digest or URL.
    row=c.execute("SELECT mime FROM legacy_attachments WHERE project_id=? AND task_id=? AND id=?",
                  (project,task,int(match.group(1)))).fetchone()
    return bool(row and row["mime"] in ("image/png","image/jpeg","image/webp","image/gif"))


def record_id(value):
    if not isinstance(value,str) or not RECORD.fullmatch(value):
        raise BoardError(400,"Provide a stable nonsecret record id")
    return value


def summary(board,c,project,principal,now):
    deadline=time.monotonic()+ANALYSIS_SECONDS
    c.set_progress_handler(lambda: int(time.monotonic()>deadline),10000)
    try:
        return _summary(board,c,project,principal,now,deadline)
    except sqlite3.OperationalError as error:
        if getattr(error,"sqlite_errorcode",None)==sqlite3.SQLITE_INTERRUPT:
            raise BoardError(503,"Overview analysis reached its time budget; no partial totals returned") from None
        raise
    finally:
        c.set_progress_handler(None,0)


def _summary(board,c,project,principal,now,deadline):
    board._permit(principal,"admin","owner","agent","viewer")
    receipts=oversight.stored_receipts(c)
    def label(value,maximum):
        return oversight.public_value(str(value or ""),receipts)[:maximum]
    rows={}
    status=Counter()
    for r in bounded(c.execute("""SELECT id,title,status,kind,agent_id,worker,lease_expires,heartbeat
             FROM workboard_tasks WHERE project_id=?""",(project,)),MAX_TASKS,"task history",deadline):
        rows[r["id"]]=r
        status[r["status"]]+=1
    # Reconstruct only native transitions in chronological event order. One
    # task can be submitted by several people through rework; count once per
    # recorded actor+task, and attribute Done to the last verified approval.
    actors={}
    seen=set()
    legacy_seen=set()
    pending={}
    approved={}
    direct={}
    legacy=Counter()
    flow=[dict(start=_iso(now-21600+i*3600),submitted=0,approved=0,direct_done=0,rework=0,legacy_playtest=0,legacy_done=0,legacy_rework=0,gate_approved=0,gate_rework=0)
          for i in range(6)]
    invalid_time=0
    event_types=NATIVE+LEGACY
    q="SELECT task_id,type,actor_id,actor,at,details FROM workboard_events WHERE project_id=? AND type IN ("+",".join("?"*len(event_types))+") ORDER BY id"
    def actor_row(a,label):
        if a not in actors:
            actors[a]={"key":actor_key(project,a),"label":oversight.public_value(str(label or "Unknown actor"),receipts)[:120],
                       "submitted_cards":0,"approved_done":0,"direct_done":0,"legacy_playtest_cards":0,"active_now":0,
                       "categories":dict.fromkeys(CATEGORIES,0)}
        return actors[a]
    def bucket(at,*fields):
        nonlocal invalid_time
        ts=timestamp(at)
        if ts is None:
            invalid_time+=1
        elif now-21600<=ts<=now:
            for field in fields:
                flow[min(5,int((ts-(now-21600))//3600))][field]+=1
    for e in bounded(c.execute(q,(project,*event_types)),MAX_ROWS,"event history",deadline):
        tid=e["task_id"]
        typ=e["type"]
        try: d=json.loads(e["details"])
        except (ValueError,TypeError):d=None
        if not isinstance(d,dict):
            # Impossible for native actions; do not infer a review from invalid metadata.
            pending.pop(tid,None);approved.pop(tid,None);direct.pop(tid,None)
            continue
        actor=e["actor_id"]
        if d.get("legacy_import") or typ in LEGACY:
            if typ in LEGACY:
                legacy[typ]+=1
                field={"task_playtest":"legacy_playtest","task_done":"legacy_done","task_rework":"legacy_rework"}.get(typ)
                if field:bucket(e["at"],field)
                if typ=="task_playtest" and tid and actor and (actor,tid) not in legacy_seen:
                    legacy_seen.add((actor,tid))
                    actor_row(actor,e["actor"])["legacy_playtest_cards"]+=1
            if tid:
                pending.pop(tid,None);approved.pop(tid,None);direct.pop(tid,None)
            continue
        if not tid:
            continue
        if typ=="submitted" and actor and d.get("review_kind") in ("review","playtest") and d.get("submitted_at")==e["at"]:
            direct.pop(tid,None)
            pending[tid]=actor
            approved.pop(tid,None)
            if (actor,tid) not in seen:
                seen.add((actor,tid))
                out=actor_row(actor,e["actor"])
                out["submitted_cards"]+=1
                out["categories"][category(rows[tid]["kind"] if tid in rows else None)]+=1
            bucket(e["at"],"submitted")
        elif typ=="approved":
            submitter=pending.pop(tid,None)
            if submitter is not None:
                approved[tid]=submitter
                bucket(e["at"],"approved")
        elif typ=="completed_direct":
            pending.pop(tid,None);approved.pop(tid,None);direct.pop(tid,None)
            if actor and d.get("method") in ("owner_marked","agent_claimed","agent_project"):
                direct[tid]=actor
                actor_row(actor,e["actor"])
                bucket(e["at"],"direct_done")
        elif typ=="rework_requested":
            pending.pop(tid,None)
            bucket(e["at"],"rework")
            approved.pop(tid,None)
        elif typ=="workflow_gate_rework":
            bucket(e["at"],"rework","gate_rework")
        elif typ=="workflow_gate_approved":
            bucket(e["at"],"gate_approved");pending.pop(tid,None);approved.pop(tid,None);direct.pop(tid,None)
        elif typ in ("workflow_step_reopened","claimed","released","lease_revoked","lease_expired","task_created","task_edited"):
            pending.pop(tid,None);approved.pop(tid,None);direct.pop(tid,None)
    for tid,actor in approved.items():
        if tid in rows and rows[tid]["status"]=="done":
            actors[actor]["approved_done"]+=1
    for tid,actor in direct.items():
        if tid in rows and rows[tid]["status"]=="done":
            actors[actor]["direct_done"]+=1
    active=defaultdict(list)
    stale=defaultdict(list)
    for tid,row in rows.items():
        if row["status"]=="in_progress":
            dest=active if row["lease_expires"] is not None and row["lease_expires"]>now else stale
            dest[row["agent_id"]].append({"task_id":tid,"title":label(row["title"],160),
                  "expires_at":_iso(row["lease_expires"]) if row["lease_expires"] else None,
                  "heartbeat":_iso(row["heartbeat"]) if row["heartbeat"] else None})
    workers=[]
    known=set()
    for worker in bounded(c.execute("SELECT id,name,last_seen FROM workboard_workers WHERE project_id=? ORDER BY last_seen DESC",(project,)),MAX_TASKS,"worker history",deadline):
        a=worker["id"];known.add(a)
        own=active.get(a,[]);old=stale.get(a,[])
        name=label(worker["name"],120)
        if own:actor_row(a,name)["active_now"]=len(own)
        workers.append({"key":actor_key(project,a),"label":name,"status":"active" if own else "stale" if old else "idle" if now-worker["last_seen"]<900 else "offline",
                        "active":own[:10],"stale":old[:10],"active_count":len(own),"stale_count":len(old),"last_seen":_iso(worker["last_seen"])})
    for a in set(active)|set(stale):
        if a and a not in known:
            own=active.get(a,[]);old=stale.get(a,[])
            if own:actor_row(a,"Unregistered worker")["active_now"]=len(own)
            workers.append({"key":actor_key(project,a),"label":"Unregistered worker","status":"active" if own else "stale",
                            "active":own[:10],"stale":old[:10],"active_count":len(own),"stale_count":len(old),"last_seen":None})
    workers.sort(key=lambda w:({"active":0,"stale":1,"idle":2,"offline":3}[w["status"]],w["label"],w["key"]))
    ranked=sorted(actors.values(),key=lambda x:(-x["submitted_cards"],-x["approved_done"],-x["direct_done"],-x["legacy_playtest_cards"],-x["active_now"],x["key"]))
    consult=[dict(r) for r in c.execute("""SELECT provider,count(*) batches,sum(successful) successful,
            sum(truncated) truncated,sum(failed) failed FROM workboard_consultations
            WHERE project_id=? GROUP BY provider ORDER BY batches DESC,provider LIMIT ?""",(project,MAX_ACTORS))]
    consult_totals=dict(c.execute("""SELECT count(*) batches,count(DISTINCT provider) provider_count,
        coalesce(sum(successful),0) successful,coalesce(sum(truncated),0) truncated,coalesce(sum(failed),0) failed
        FROM workboard_consultations WHERE project_id=?""",(project,)).fetchone())
    progress=[]
    for r in c.execute("""SELECT id,task_id,kind,reference,caption,at FROM workboard_overview_progress
         WHERE project_id=? ORDER BY at DESC,id DESC LIMIT ?""",(project,MAX_PROGRESS)):
        out=dict(r)
        if out["kind"]=="attachment":
            if not optional_attachment(c,project,out["task_id"],out["reference"]):continue
        else:
            try:safe_link(out["reference"])
            except BoardError:continue
        if oversight.public_value(out["reference"],receipts)!=out["reference"]:continue
        progress.append(out)
    suggestions=[]
    # Optional migration adapter: recent original images on Done cards are
    # discovery suggestions, never automatically pinned or deemed approved.
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='legacy_attachments'").fetchone():
        for r in c.execute("""SELECT l.id,l.task_id,t.title FROM legacy_attachments l JOIN workboard_tasks t
                 ON t.project_id=l.project_id AND t.id=l.task_id
                 WHERE l.project_id=? AND t.status='done' AND l.mime IN ('image/png','image/jpeg','image/webp','image/gif')
                 AND NOT EXISTS (SELECT 1 FROM workboard_overview_progress p WHERE p.project_id=l.project_id AND p.task_id=l.task_id
                      AND p.kind='attachment' AND p.reference='legacy-'||l.id)
                 ORDER BY l.id DESC LIMIT 6""",(project,)):
            ref="legacy-"+str(r["id"])
            if ATTACHMENT.fullmatch(ref):
                suggestions.append({"kind":"attachment","reference":ref,"task_id":r["task_id"],"caption":label(r["title"],140)})
    recent=[dict(r) for r in c.execute("""SELECT id,provider,task_id,successful,truncated,failed,source,at
         FROM workboard_consultations WHERE project_id=? ORDER BY at DESC,id DESC LIMIT 25""",(project,))]
    result={"as_of":_iso(now),"project_status":{"total":len(rows),"by_status":{k:status[k] for k in ("ready","blocked","review","playtest","done","in_progress")},
                   "active_leases":sum(map(len,active.values())),"stale_leases":sum(map(len,stale.values()))},
            "contributions":{"actors":ranked[:MAX_ACTORS],"actor_count":len(ranked),"submitted_cards":len(seen),
              "approved_done":sum(x["approved_done"] for x in ranked),"direct_done":sum(x["direct_done"] for x in ranked),"legacy_playtest_cards":len(legacy_seen),"legacy_events":dict(legacy),
              "categories":{k:sum(a["categories"][k] for a in ranked) for k in CATEGORIES}},
            "workers":{"items":workers[:MAX_ACTORS],"count":len(workers),"by_status":dict(Counter(w["status"] for w in workers))},
            "flow":{"buckets":flow,"invalid_time":invalid_time,"window_hours":6},
            "consultations":{"providers":consult,**consult_totals,"source":"explicit_owner_records","recent":recent,"legacy_unclassified_receipts":legacy["run_receipt"]},
            "progress":progress,"suggested_images":suggestions,"can_manage":principal["role"] in ("owner","admin")}
    # Never surface raw receipts, secret-shaped historical labels or metadata.
    if time.monotonic()>deadline:
        raise BoardError(503,"Overview analysis reached its time budget; no partial totals returned")
    return oversight.public_value(result,receipts)


def mutation(board,c,project,tail,method,query,body,principal,now):
    board._permit(principal,"admin","owner")
    if query:
        raise BoardError(400,"Overview mutations do not accept query parameters")
    oversight.reject_visible_secrets([tail,body],oversight.stored_receipts(c))
    at=_iso(now);actor=board._principal_id(principal)
    if method=="POST" and tail==["consultations"]:
        _only(body,{"id","provider","task_id","successful","truncated","failed","source"})
        ident=record_id(body.get("id"));tid=_id(body.get("task_id"));board._task(c,project,tid)
        provider=body.get("provider")
        if not isinstance(provider,str) or not PROVIDER.fullmatch(provider):
            raise BoardError(400,"Provide a short explicit provider label")
        counts=tuple(body.get(k) for k in ("successful","truncated","failed"))
        if any(type(n) is not int or not 0<=n<=1000 for n in counts) or not 1<=sum(counts)<=1000:
            raise BoardError(400,"Consultation batch must report 1Ã¢â‚¬â€œ1000 explicit outcomes")
        source=oversight._label(body.get("source",""),"Evidence source",160)
        vals=(provider,tid,*counts,source)
        old=c.execute("SELECT provider,task_id,successful,truncated,failed,source FROM workboard_consultations WHERE project_id=? AND id=?",(project,ident)).fetchone()
        if old:
            if tuple(old)!=vals:raise BoardError(409,"This batch id already records different outcomes")
            return {"id":ident,"replayed":True}
        if c.execute("SELECT count(*) FROM workboard_consultations WHERE project_id=?",(project,)).fetchone()[0]>=MAX_CONSULTATIONS:
            raise BoardError(429,"Consultation record capacity reached")
        c.execute("INSERT INTO workboard_consultations(project_id,id,provider,task_id,successful,truncated,failed,source,actor_id,at) VALUES(?,?,?,?,?,?,?,?,?,?)",(project,ident,*vals,actor,at))
        board._event(c,project,tid,"consultation_recorded",principal,{"id":ident,"provider":provider,"successful":counts[0],"truncated":counts[1],"failed":counts[2]},at)
        return {"id":ident,"replayed":False}
    if method=="POST" and tail==["progress"]:
        _only(body,{"id","task_id","kind","reference","caption"})
        ident=record_id(body.get("id"));tid=_id(body.get("task_id"));task=board._task(c,project,tid)
        kind=body.get("kind");reference=body.get("reference")
        if kind=="link":
            safe_link(reference)
            try:evidence=json.loads(task["review_evidence"] or "{}")
            except (ValueError,TypeError):evidence={}
            value=evidence.get("evidence",[]) if isinstance(evidence,dict) else []
            if not contains_link(value,reference):
                raise BoardError(400,"Pin a link from existing recorded task review evidence")
        elif kind=="attachment":
            if not isinstance(reference,str) or not optional_attachment(c,project,tid,reference):
                raise BoardError(400,"Select an existing project-scoped image attachment")
        else:raise BoardError(400,"Select an existing evidence link or image attachment")
        caption=oversight._label(body.get("caption",""),"Caption",140)
        vals=(tid,kind,reference,caption)
        old=c.execute("SELECT task_id,kind,reference,caption FROM workboard_overview_progress WHERE project_id=? AND id=?",(project,ident)).fetchone()
        if old:
            if tuple(old)!=vals:raise BoardError(409,"This pin id already records different evidence")
            return {"id":ident,"replayed":True}
        if c.execute("SELECT 1 FROM workboard_overview_progress WHERE project_id=? AND task_id=? AND kind=? AND reference=?",(project,tid,kind,reference)).fetchone():
            raise BoardError(409,"This evidence is already pinned")
        if c.execute("SELECT count(*) FROM workboard_overview_progress WHERE project_id=?",(project,)).fetchone()[0]>=MAX_PROGRESS:
            raise BoardError(429,"Unpin an existing progress item first")
        c.execute("INSERT INTO workboard_overview_progress(project_id,id,task_id,kind,reference,caption,actor_id,at) VALUES(?,?,?,?,?,?,?,?)",(project,ident,*vals,actor,at))
        board._event(c,project,tid,"overview_evidence_pinned",principal,{"id":ident,"kind":kind},at)
        return {"id":ident,"replayed":False}
    if method=="DELETE" and len(tail)==2 and tail[0]=="progress":
        _only(body,set());ident=record_id(tail[1])
        old=c.execute("SELECT task_id FROM workboard_overview_progress WHERE project_id=? AND id=?",(project,ident)).fetchone()
        if old:
            c.execute("DELETE FROM workboard_overview_progress WHERE project_id=? AND id=?",(project,ident))
            board._event(c,project,old["task_id"],"overview_evidence_unpinned",principal,{"id":ident},at)
        return {"id":ident,"removed":bool(old)}
    raise BoardError(404,"Overview route not found")
