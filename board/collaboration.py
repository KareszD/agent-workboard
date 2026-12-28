"""Project-scoped structured conversation and compact durable event cursors.

Messages are inert advisory records. No process, shell, provider, connector,
remote notification, task reassignment, approval or lease transfer is executed.
The existing Workboard task/event transaction and auth gates are authoritative.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import time
import unicodedata

from .auth import Auth, AuthError
from .domain import BoardError, _commit, _decode, _id, _iso, _json, _number, _only, _paths, _priority, _slug, _text

CHAT_SCHEMA = """
CREATE TABLE IF NOT EXISTS workboard_task_messages (
 project_id TEXT NOT NULL, task_id TEXT NOT NULL, id TEXT NOT NULL,
 event_id INTEGER NOT NULL UNIQUE REFERENCES workboard_events(id) ON DELETE RESTRICT,
 author_id TEXT NOT NULL, author_actor_id TEXT, author_member_id TEXT, author_role TEXT NOT NULL,
 author_kind TEXT NOT NULL, author_label TEXT NOT NULL,
 message_type TEXT NOT NULL CHECK(message_type IN ('discussion','handoff','escalation','decision','ack')),
 body TEXT NOT NULL, mentions TEXT NOT NULL, data TEXT NOT NULL, workflow TEXT,
 request_scope TEXT NOT NULL, key_digest TEXT NOT NULL, request_digest TEXT NOT NULL,
 created_at TEXT NOT NULL,
 PRIMARY KEY(project_id,id), UNIQUE(project_id,request_scope,key_digest),
 FOREIGN KEY(project_id,task_id) REFERENCES workboard_tasks(project_id,id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS workboard_message_task_event ON workboard_task_messages(project_id,task_id,event_id);
"""
MAX_MENTIONS=16
MAX_FILES=32
MAX_MESSAGES_PER_PROJECT=100000
MAX_MESSAGES_PER_ACTOR=10000
TYPES=("discussion","handoff","escalation","decision","ack")
TOKEN_ID=re.compile(r"tok_[a-f0-9]{24}\Z")
MEMBER_ID=re.compile(r"member_[a-f0-9]{32}\Z")
MESSAGE_ID=re.compile(r"msg_[a-f0-9]{32}\Z")
REQUEST_KEY=re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{7,95}\Z")
RUN_ID=re.compile(r"wr_[a-f0-9]{32}\Z")
RUNNER_ID=re.compile(r"runner_[a-f0-9]{32}\Z")
# Reject common credential formats, known board secrets, and the shape of the
# 32-byte URL-safe lease receipt. This is a conservative safety guard, not a
# universal secret detector; users must still keep all secrets out of chat.
SECRET=re.compile(
 r"(?i)(?:awb_|aws_|awp_|awo_|awc_|awq_|gh[pousr]_|github_pat_)[A-Za-z0-9_-]{12,}"
 r"|sk-[A-Za-z0-9_-]{20,}|-----BEGIN [^-]{0,40}PRIVATE KEY-----"
 r"|(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])"
 r"|(?i:Bearer )[A-Za-z0-9._~+/-]{16,}"
)
EVENT_TYPES={
 "project_created","task_created","task_edited","task_routing_changed","routing_changed",
 "claimed","heartbeat","checkpoint","released","submitted","approved","rework_requested",
 "completed_direct","completion_policy_changed",
 "lease_revoked","lease_expired","commented","runner_registered","runner_enabled","runner_disabled",
 "workflow_template_published","workflow_started","workflow_held","workflow_resumed",
 "workflow_step_reopened","workflow_gate_rework","workflow_gate_approved","task_message_posted",
 # v0.3/next modules may add additional specific event types after review.
 "runner_sharing_changed","runner_sharing_consent","task_requester_adopted",
 "consultation_recorded","overview_evidence_pinned","overview_evidence_unpinned",
 "execution_reported","usage_reported","evidence_reported","git_delivery_recorded"
}


def digest(obj):
    raw=json.dumps(obj,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def table_exists(c,name):
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone() is not None


def fresh_principal(board,c,project,principal):
    """Revalidate current authority in the same read/write transaction."""
    resolver=getattr(board,"_fresh_member_principal",None)
    if resolver is not None:
        principal=resolver(c,principal)
    elif isinstance(principal.get("id"),str) and TOKEN_ID.fullmatch(principal["id"]) and table_exists(c,"auth_tokens"):
        row=c.execute("SELECT id,name,role,project,revoked_at FROM auth_tokens WHERE id=?",(principal["id"],)).fetchone()
        if (row is None or row["revoked_at"] is not None or row["role"]!=principal["role"]
                or row["project"]!=principal.get("project")):
            raise BoardError(401,"Credential is no longer active")
        principal={**principal,"name":row["name"]}
    board._scope(principal,project)
    return principal


def message_id(value):
    if not isinstance(value,str) or not MESSAGE_ID.fullmatch(value):
        raise BoardError(400,"Invalid message id")
    return value


def actor_id(value):
    if not isinstance(value,str) or not (TOKEN_ID.fullmatch(value) or MEMBER_ID.fullmatch(value) or RUNNER_ID.fullmatch(value)):
        raise BoardError(400,"Mention or target must be an exact scoped actor id")
    return value


def safe_text(value,label,maximum=8000,required=False):
    value=_text(value,label,maximum=maximum,required=required)
    if SECRET.search(value) or any(unicodedata.category(x)=="Cf" for x in value):
        raise BoardError(400,f"{label} must not contain credentials, lease receipts or hidden control characters")
    return value


def label(value,fallback):
    if not isinstance(value,str):
        return fallback
    value=value.strip()[:80]
    if (not value or SECRET.search(value) or re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b",value)
        or not re.fullmatch(r"[\w .'-]+",value) or any(unicodedata.category(x) in ("Cc","Cs","Cf") for x in value)
        or value.casefold().startswith(("awb_","aws_","awp_","awo_","awc_","awq_","tok_","member_","runner_","pair_"))):
        return fallback
    return value


def principal_kind(principal):
    kind=principal.get("credential_kind")
    return kind if kind in ("human","runner") else "legacy"


def author_view_from_principal(principal):
    kind=principal_kind(principal)
    role=principal["role"]
    # Do not expose a child machine label/path or private provider metadata.
    if kind=="runner" or (kind=="legacy" and role=="agent"):
        name="Agent"
    else:
        name=label(principal.get("member_name") or principal.get("name"),role.capitalize())
    member=principal.get("member_id")
    return {"id":str(principal["id"]),"member_id":member if isinstance(member,str) and MEMBER_ID.fullmatch(member) else None,
            "role":role,"credential_kind":kind,"label":name}


def _member_actor(c,project,mid):
    if not table_exists(c,"auth_members") or not table_exists(c,"auth_member_projects"):
        return None
    row=c.execute("""SELECT m.id,m.name,m.admin,p.role AS project_role
                     FROM auth_members m LEFT JOIN auth_member_projects p
                       ON p.member_id=m.id AND p.project_id=? AND p.revoked_at IS NULL
                     WHERE m.id=? AND m.revoked_at IS NULL AND (m.admin=1 OR p.member_id IS NOT NULL)""",
                  (project,mid)).fetchone()
    if row is None:
        return None
    role="admin" if row["admin"] else row["project_role"]
    return {"id":mid,"member_id":mid,"role":role,"credential_kind":"member",
            "label":label(row["name"],"Member")}


def _token_actor(c,project,tid,known=False):
    if not table_exists(c,"auth_tokens"):
        return None
    row=c.execute("SELECT id,name,role,project,created_at,revoked_at FROM auth_tokens WHERE id=? AND revoked_at IS NULL",(tid,)).fetchone()
    # Do not expose or resolve a global admin credential as a mention.
    if row is None or row["project"]!=project or row["role"]=="admin":
        return None
    if not known and c.execute("""SELECT 1 FROM workboard_events WHERE project_id=? AND actor_id=?
            UNION ALL SELECT 1 FROM workboard_workers WHERE project_id=? AND id=?
            UNION ALL SELECT 1 FROM workboard_runners WHERE project_id=? AND credential_id=? LIMIT 1""",
            (project,tid,project,tid,project,tid)).fetchone() is None:
        return None
    try:
        # v0.3 adds a full grant validator that rechecks member revocation,
        # exact project membership and active parent for paired child tokens.
        # v0.2.5 fallback is the old scoped-token check; never infer members.
        if table_exists(c,"auth_credential_grants"):
            resolver=getattr(Auth,"principal_for_row",None)
            if resolver is None:
                return None  # fail closed for unmigrated auth integration
            principal=resolver(c,row)
        else:
            principal=Auth.public(row)
    except AuthError:
        return None
    if principal["role"]=="admin" or principal["project"]!=project:
        return None
    return author_view_from_principal(principal)


def _runner_actor(c,project,rid):
    row=c.execute("SELECT credential_id FROM workboard_runners WHERE project_id=? AND id=?",
                  (project,rid)).fetchone()
    if row is None:
        return None
    actor=_token_actor(c,project,row["credential_id"],known=True)
    if actor is None or actor["role"]!="agent" or actor["credential_kind"]=="human":
        return None
    # Presence/admission is intentionally not required to mention a registered
    # runner. The active credential must still be valid; no work is assigned.
    return {**actor,"id":rid,"credential_kind":"runner","label":"Agent"}


def active_actor(c,project,aid):
    aid=actor_id(aid)
    if MEMBER_ID.fullmatch(aid):
        return _member_actor(c,project,aid)
    if RUNNER_ID.fullmatch(aid):
        return _runner_actor(c,project,aid)
    actor=_token_actor(c,project,aid)
    if actor is None or actor["credential_kind"]!="legacy":
        return None  # mapped humans/runners use the member/runner public id
    if c.execute("SELECT 1 FROM workboard_runners WHERE project_id=? AND credential_id=?",
                 (project,aid)).fetchone():
        return None  # registered legacy runner also uses its public runner id
    return actor


def public_actor_id(c,project,author):
    if author["credential_kind"]=="human" and author["member_id"]:
        return author["member_id"]
    if author["role"]=="admin":
        return author["member_id"]  # legacy global admin has no scoped public mention id
    row=c.execute("SELECT id FROM workboard_runners WHERE project_id=? AND credential_id=?",
                  (project,author["id"])).fetchone()
    if row is not None and _runner_actor(c,project,row["id"]) is not None:
        return row["id"]
    return author["id"] if author["credential_kind"]=="legacy" else None


def queries(query,names):
    if set(query)-names or any(len(v)!=1 for v in query.values()):
        raise BoardError(400,"Invalid or ambiguous structured chat/event query")


def actors_page(c,project,query):
    queries(query,{"after","limit"})
    limit=_number(query.get("limit",["50"])[0],"limit",1,100)
    after=query.get("after",[""])[0]
    if after:
        actor_id(after)
    candidates=[]
    if table_exists(c,"auth_members") and table_exists(c,"auth_member_projects"):
        candidates += [r[0] for r in c.execute("""SELECT DISTINCT m.id FROM auth_members m
                LEFT JOIN auth_member_projects p ON p.member_id=m.id AND p.project_id=? AND p.revoked_at IS NULL
                WHERE m.id>? AND m.revoked_at IS NULL AND (m.admin=1 OR p.member_id IS NOT NULL)
                ORDER BY m.id LIMIT ?""",(project,after,limit+1))]
    candidates += [r[0] for r in c.execute("""SELECT id FROM workboard_runners
            WHERE project_id=? AND id>? ORDER BY id LIMIT ?""",(project,after,limit+1))]
    if table_exists(c,"auth_tokens"):
        # Exclude mapped principals before pagination, not merely in the
        # rendered page: otherwise next_after can reveal a private token id.
        legacy_only = (" AND NOT EXISTS(SELECT 1 FROM auth_credential_grants g WHERE g.token_id=a.id)"
                       if table_exists(c,"auth_credential_grants") else "")
        candidates += [r[0] for r in c.execute("""SELECT a.id FROM auth_tokens a WHERE a.id>? AND a.revoked_at IS NULL
          AND a.project=? AND a.role!='admin'
          AND NOT EXISTS(SELECT 1 FROM workboard_runners r WHERE r.project_id=a.project AND r.credential_id=a.id)
          AND (EXISTS(SELECT 1 FROM workboard_events e WHERE e.project_id=a.project AND e.actor_id=a.id)
               OR EXISTS(SELECT 1 FROM workboard_workers w WHERE w.project_id=a.project AND w.id=a.id))
          """+ legacy_only + " ORDER BY a.id LIMIT ?",(after,project,limit+1))]
    candidates=sorted(candidates)
    examined=candidates[:limit]
    result=[]
    for aid in examined:
        value=active_actor(c,project,aid)
        # Stable member id is preferred for humans; execution credential ids
        # are exact identities for agent mentions. Legacy ids remain valid.
        if value is not None and (not TOKEN_ID.fullmatch(aid) or value["credential_kind"]=="legacy"):
            result.append(value)
    return {"actors":result,"next_after":examined[-1] if examined else after,
            "has_more":len(candidates)>limit,"limit":limit}



def _normalize(board,body,principal):
    _only(body,{"type","body","mentions","data","message_key","lease_id","runner_id"})
    kind=body.get("type","discussion")
    if kind not in TYPES:
        raise BoardError(400,"Unknown message type")
    key=body.get("message_key")
    if not isinstance(key,str) or not REQUEST_KEY.fullmatch(key) or re.search(r"(?i)(?:awo_|awc_|awq_)[A-Za-z0-9_-]{20,}",key):
        raise BoardError(400,"message_key must be an 8-96 character stable local idempotency key")
    text=safe_text(body.get("body",""),"body",8000,kind in ("discussion","escalation","decision"))
    mentions=body.get("mentions",[])
    if not isinstance(mentions,list) or len(mentions)>MAX_MENTIONS:
        raise BoardError(400,"mentions must be a bounded list of scoped actor ids")
    mentions=[actor_id(a) for a in mentions]
    if len(set(mentions))!=len(mentions):
        raise BoardError(400,"Duplicate mention")
    data=body.get("data",{})
    _only(data,{
        "discussion":set(),
        "handoff":{"progress","next_action","blocker","files","commit_sha","target"},
        "escalation":{"category","priority","requested_decision","reference_id"},
        "decision":{"disposition","reference_id"},
        "ack":{"reference_id"}
    }[kind])
    normalized={}
    if kind=="handoff":
        receipt=body.get("lease_id")
        if not isinstance(receipt,str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}",receipt):
            raise BoardError(400,"Handoff requires the exact current lease_id")
        runner=body.get("runner_id")
        if runner is not None:
            runner=board._runner_id(runner)
        files=data.get("files",[])
        if not isinstance(files,list) or len(files)>MAX_FILES:
            raise BoardError(400,"Handoff files must be a list of at most 32 relative path labels")
        files=_paths(files)
        if any(SECRET.search(p) for p in files):
            raise BoardError(400,"Handoff file labels must not contain credentials")
        normalized={"progress":safe_text(data.get("progress",""),"progress",4000,True),
                    "next_action":safe_text(data.get("next_action",""),"next_action",2000,True),
                    "blocker":safe_text(data.get("blocker",""),"blocker",2000),
                    "files":files,"commit_sha":_commit(data.get("commit_sha",""))}
        if SECRET.search(normalized["commit_sha"]):
            raise BoardError(400,"Commit reference must not contain credentials or lease receipts")
        if "target" in data:
            normalized["target"]=actor_id(data["target"])
        # Proof enters the one-way request digest only. Never put the receipt,
        # its digest or a runner id into stored message payloads/events.
        proof=[board._lease_digest(receipt),runner]
    else:
        if "lease_id" in body or "runner_id" in body:
            raise BoardError(400,"Lease and runner proof are only accepted for handoffs")
        proof=None
    if kind=="escalation":
        category=data.get("category","blocker")
        if category not in ("blocker","review","resources","policy","other"):
            raise BoardError(400,"Invalid escalation category")
        normalized={"category":category,"priority":_priority(data.get("priority","P2")),
                    "requested_decision":safe_text(data.get("requested_decision",""),"requested_decision",2000,True)}
    if kind=="decision":
        board._permit(principal,"admin","owner")
        disposition=data.get("disposition")
        if disposition not in ("recorded","recommend","defer","decline"):
            raise BoardError(400,"Invalid advisory decision disposition")
        normalized={"disposition":disposition}
    if kind=="ack":
        if mentions:
            raise BoardError(400,"Acknowledgments cannot add new mentions")
        normalized["reference_id"]=message_id(data.get("reference_id"))
    elif kind in ("escalation","decision") and "reference_id" in data:
        normalized["reference_id"]=message_id(data["reference_id"])
    if len(_json([text,mentions,normalized]).encode("utf-8"))>32*1024:
        raise BoardError(400,"Message exceeds 32 KiB")
    return kind,key,text,mentions,normalized,proof


def _message(c,project,task_id,mid):
    row=c.execute("""SELECT * FROM workboard_task_messages WHERE project_id=? AND task_id=? AND id=?""",
                  (project,task_id,message_id(mid))).fetchone()
    if row is None:
        raise BoardError(404,"Task message not found")
    return row


def adopted_human(c,aid):
    if not isinstance(aid,str) or not TOKEN_ID.fullmatch(aid) or not table_exists(c,"auth_credential_grants"):
        return None
    # Durable historical identity only: revoked human grants still identify
    # the author. Never turn a paired execution credential into a human.
    return c.execute("""SELECT g.member_id,m.name FROM auth_credential_grants g
                        JOIN auth_members m ON m.id=g.member_id WHERE g.token_id=? AND g.kind='human'""",(aid,)).fetchone()


def message_view(c,row):
    mentions=_decode(row["mentions"],[])
    data=_decode(row["data"],{})
    author={"id":row["author_actor_id"],"member_id":row["author_member_id"],
            "role":row["author_role"],"credential_kind":row["author_kind"],"label":row["author_label"]}
    # Preserve immutable stored audit and exact request digest. Public views
    # reconcile old legacy ids once a durable human grant exists.
    human=adopted_human(c,row["author_id"]) if author["credential_kind"]=="legacy" else None
    if human is not None:
        author.update(id=human["member_id"],member_id=human["member_id"],credential_kind="human",
                      label=label(human["name"],"Member"))
    def public_target(aid):
        human=adopted_human(c,aid)
        return human["member_id"] if human is not None else aid
    mentions=[public_target(aid) for aid in mentions]
    if row["message_type"]=="handoff" and "target" in data:
        data["target"]=public_target(data["target"])
    return {"id":row["id"],"task_id":row["task_id"],"cursor":row["event_id"],"type":row["message_type"],
            "body":row["body"],"mentions":mentions,"data":data,
            "workflow":_decode(row["workflow"],None),"created_at":row["created_at"],"author":author}



def _workflow_reference(c,project,task_id):
    if not table_exists(c,"workboard_workflow_steps"):
        return None
    row=c.execute("""SELECT run_id,step_key,role,attempt FROM workboard_workflow_steps
                     WHERE project_id=? AND task_id=?""",(project,task_id)).fetchone()
    return dict(row) if row is not None else None


def post_message(board,c,project,task_id,body,principal,now):
    board._permit(principal,"admin","owner","agent")
    task=board._task(c,project,task_id)
    kind,key,text,mentions,data,proof=_normalize(board,body,principal)
    # Exact live receipt copies are prohibited even when concatenated into
    # other words or represented as a hexadecimal Git object id. The proof
    # field and its one-way digest are intentionally not message content.
    content=_json([text,mentions,data])
    if body.get("lease_id") and body["lease_id"] in content:
        raise BoardError(400,"Message content must not contain lease receipts")
    if any(row[0] in content for row in c.execute(
            "SELECT lease_id FROM workboard_tasks WHERE project_id=? AND lease_id IS NOT NULL AND lease_id!=''",(project,))):
        raise BoardError(400,"Message content must not contain lease receipts")
    author=author_view_from_principal(principal)
    scope="member:"+author["member_id"] if author["credential_kind"]=="human" and author["member_id"] else "credential:"+author["id"]
    key_digest=hashlib.sha256(key.encode("ascii")).hexdigest()
    request_digest=digest([task_id,kind,text,mentions,data,proof])
    # Explicit adoption links the original legacy human credential to the
    # member forever, including after token revocation. Accept exact retries
    # across that alias only; never combine paired child credentials.
    if author["credential_kind"]=="human" and author["member_id"] and table_exists(c,"auth_credential_grants"):
        old_rows=c.execute("""SELECT * FROM workboard_task_messages WHERE project_id=? AND key_digest=?
                   AND (request_scope=? OR request_scope IN (SELECT 'credential:'||token_id
                         FROM auth_credential_grants WHERE member_id=? AND kind='human')) LIMIT 2""",
                   (project,key_digest,scope,author["member_id"])).fetchall()
    else:
        old_rows=c.execute("""SELECT * FROM workboard_task_messages WHERE project_id=? AND request_scope=? AND key_digest=?""",
                           (project,scope,key_digest)).fetchall()
    if len(old_rows)>1:
        raise BoardError(409,"message_key has conflicting historical identity receipts")
    old=old_rows[0] if old_rows else None
    if old is not None:
        if not secrets.compare_digest(old["request_digest"],request_digest):
            raise BoardError(409,"message_key already used with a different message")
        # Historical exact replay is not a new handoff, lease mutation or event.
        # Sender auth and project/role are rechecked before this path.
        return {"message":message_view(c,old),"replayed":True}
    targets=list(mentions)
    if kind=="handoff" and data.get("target"):
        targets.append(data["target"])
    for aid in set(targets):
        if active_actor(c,project,aid) is None:
            raise BoardError(400,"Mention or target is not an active actor in this project")
    if "reference_id" in data:
        _message(c,project,task_id,data["reference_id"])
    if kind=="handoff":
        board._assert_lease(task,{"lease_id":body.get("lease_id")},principal,now)
        board._assert_runner_claim(c,project,task,body.get("runner_id"))
    if c.execute("SELECT count(*) FROM workboard_task_messages WHERE project_id=?",(project,)).fetchone()[0]>=MAX_MESSAGES_PER_PROJECT:
        raise BoardError(429,"Project message quota reached")
    if author["credential_kind"]=="human" and author["member_id"] and table_exists(c,"auth_credential_grants"):
        actor_count=c.execute("""SELECT count(*) FROM workboard_task_messages WHERE project_id=?
             AND (request_scope=? OR request_scope IN (SELECT 'credential:'||token_id
                  FROM auth_credential_grants WHERE member_id=? AND kind='human'))""",
             (project,scope,author["member_id"])).fetchone()[0]
    else:
        actor_count=c.execute("""SELECT count(*) FROM workboard_task_messages WHERE project_id=? AND request_scope=?""",
                              (project,scope)).fetchone()[0]
    if actor_count>=MAX_MESSAGES_PER_ACTOR:
        raise BoardError(429,"Actor message quota reached")
    mid,at=f"msg_{secrets.token_hex(16)}",_iso(now)
    workflow=_workflow_reference(c,project,task_id)
    # Store safe actor provenance and compact message pointer in the same
    # append-only durable event table. No body, mention list, worker label,
    # receipt, machine path, provider or pairing information in this event.
    event=c.execute("""INSERT INTO workboard_events(project_id,task_id,type,actor_id,actor,at,details)
                       VALUES(?,?,?,?,?,?,?)""",
                    (project,task_id,"task_message_posted",author["id"],author["label"],at,
                     _json({"message_id":mid,"message_type":kind}))).lastrowid
    c.execute("""INSERT INTO workboard_task_messages
                 (project_id,task_id,id,event_id,author_id,author_actor_id,author_member_id,author_role,author_kind,author_label,
                  message_type,body,mentions,data,workflow,request_scope,key_digest,request_digest,created_at)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (project,task_id,mid,event,author["id"],public_actor_id(c,project,author),author["member_id"],author["role"],author["credential_kind"],
               author["label"],kind,text,_json(mentions),_json(data),_json(workflow) if workflow else None,
               scope,key_digest,request_digest,at))
    return {"message":message_view(c,_message(c,project,task_id,mid)),"replayed":False}


def messages_page(c,project,task_id,query):
    queries(query,{"after","before","limit"})
    limit=_number(query.get("limit",["50"])[0],"limit",1,100)
    if "after" in query and "before" in query:
        raise BoardError(400,"Use after or before, not both")
    direction="newer" if "after" in query else "older"
    sql="SELECT * FROM workboard_task_messages WHERE project_id=? AND task_id=?"
    params=[project,task_id]
    if direction=="newer":
        after=_number(query["after"][0],"after",0,999999999999)
        sql+=" AND event_id>? ORDER BY event_id ASC"
        params.append(after)
    else:
        if "before" in query:
            before=_number(query["before"][0],"before",1,999999999999)
            sql+=" AND event_id<?"
            params.append(before)
        sql+=" ORDER BY event_id DESC"
    rows=c.execute(sql+" LIMIT ?",(*params,limit+1)).fetchall()
    page=rows[:limit]
    if direction=="older":
        page.reverse()
    latest=c.execute("""SELECT COALESCE(MAX(event_id),0) FROM workboard_task_messages
                         WHERE project_id=? AND task_id=?""",(project,task_id)).fetchone()[0]
    return {"messages":[message_view(c,row) for row in page],"latest_cursor":latest,"direction":direction,
            "next_after":page[-1]["event_id"] if page else after if direction=="newer" else latest,
            "next_before":page[0]["event_id"] if page else None,"has_more":len(rows)>limit,"limit":limit}


def is_message_read(method,tail):
    return method=="GET" and (tail==["chat","actors"] or
        len(tail) in (3,4) and tail[0]=="tasks" and tail[2]=="messages")


def is_message_write(method,tail):
    return method=="POST" and len(tail)==3 and tail[0]=="tasks" and tail[2]=="messages"


def handle_messages(board,c,project,method,tail,query,body,principal,now):
    if method=="GET" and tail==["chat","actors"]:
        return actors_page(c,project,query)
    if len(tail) not in (3,4) or tail[0]!="tasks" or tail[2]!="messages":
        raise BoardError(404,"Message route not found")
    task_id=_id(tail[1])
    board._task(c,project,task_id)
    if method=="GET":
        if len(tail)==4:
            queries(query,set())
            return {"message":message_view(c,_message(c,project,task_id,tail[3]))}
        return messages_page(c,project,task_id,query)
    if method=="POST" and len(tail)==3:
        queries(query,set())
        return post_message(board,c,project,task_id,body,principal,now)
    raise BoardError(404,"Message route not found")



def feed_parameters(query,waiting=False):
    names={"since","limit"}|({"timeout"} if waiting else set())
    queries(query,names)
    if waiting and "since" not in query:
        raise BoardError(400,"Event wait requires a durable since cursor")
    since=_number(query.get("since",["0"])[0],"since",0,999999999999)
    limit=_number(query.get("limit",["50"])[0],"limit",1,100)
    timeout=_number(query.get("timeout",["10"])[0],"timeout",0,10) if waiting else 0
    return since,limit,timeout


def _compact_event(row):
    task=row["task_id"]
    if not isinstance(task,str) or not re.fullmatch(r"T-[1-9][0-9]{0,11}",task):
        task=None
    at=row["at"]
    if not isinstance(at,str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)",at):
        at=None
    event={"id":row["id"],"type":row["type"] if row["type"] in EVENT_TYPES else "other","task_id":task,"at":at}
    if row["message_id"] is not None and MESSAGE_ID.fullmatch(row["message_id"]) and row["message_type"] in TYPES:
        event.update(message_id=row["message_id"],message_type=row["message_type"])
    if isinstance(row["workflow_run_id"],str) and RUN_ID.fullmatch(row["workflow_run_id"]):
        event["workflow_run_id"]=row["workflow_run_id"]
    return event


def event_snapshot(board,project,query,principal,waiting=False):
    """True read-only, scoped event cursor; no task reaping, presence or fences."""
    project=_slug(project)
    board._scope(principal,project)
    board._permit(principal,"admin","owner","agent","viewer")
    since,limit,_=feed_parameters(query,waiting)
    c=board._connect()
    try:
        c.execute("PRAGMA query_only=ON")
        c.execute("BEGIN")
        board._project(c,project)
        principal=fresh_principal(board,c,project,principal)
        board._permit(principal,"admin","owner","agent","viewer")
        latest=c.execute("SELECT COALESCE(MAX(id),0) FROM workboard_events WHERE project_id=?",(project,)).fetchone()[0]
        if since>latest:
            raise BoardError(400,"since exceeds the current project cursor")
        if since==latest:
            return {"events":[],"next_cursor":since,"latest_cursor":latest,"has_more":False,"limit":limit}
        # Deliberately never select raw details, body, actor name/credential,
        # provider/runner state or machine metadata. Scoped consumers resolve
        # details through the ordinary task/message/workflow read APIs.
        rows=c.execute("""SELECT e.id,e.type,e.task_id,e.at,m.id AS message_id,m.message_type,
                                 s.run_id AS workflow_run_id
                          FROM workboard_events e
                          LEFT JOIN workboard_task_messages m ON m.project_id=e.project_id AND m.event_id=e.id
                          LEFT JOIN workboard_workflow_steps s ON s.project_id=e.project_id AND s.task_id=e.task_id
                          WHERE e.project_id=? AND e.id>? ORDER BY e.id ASC LIMIT ?""",
                       (project,since,limit+1)).fetchall()
        page=rows[:limit]
        return {"events":[_compact_event(r) for r in page],"next_cursor":page[-1]["id"] if page else since,
                "latest_cursor":latest,"has_more":len(rows)>limit,"limit":limit}
    finally:
        c.close()
