"""Optional authenticated GitHub-compatible event intake, disabled by default.

Only the trusted local board operator can configure each repository mapping
and distinct HMAC secret. No outbound network, provider API, repo checkout,
automatic task action, credential issuance or arbitrary URL fetch is performed.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path

from .domain import BoardError,_slug,_iso,_id,_json

SCHEMA="""
CREATE TABLE IF NOT EXISTS workboard_git_deliveries (
 project_id TEXT NOT NULL REFERENCES workboard_projects(id) ON DELETE CASCADE,
 repository_alias TEXT NOT NULL, repository_id INTEGER NOT NULL,
 delivery_id TEXT NOT NULL, body_digest TEXT NOT NULL,
 event_kind TEXT NOT NULL, object_id INTEGER NOT NULL, commit_sha TEXT,
 source_at TEXT, received_at TEXT NOT NULL, record TEXT NOT NULL,
 PRIMARY KEY(project_id,repository_alias,delivery_id),
 UNIQUE(project_id,repository_alias,body_digest)
);
CREATE INDEX IF NOT EXISTS workboard_git_deliveries_commit ON workboard_git_deliveries(project_id,repository_alias,repository_id,commit_sha,source_at);
CREATE TABLE IF NOT EXISTS workboard_git_task_links (
 project_id TEXT NOT NULL, task_id TEXT NOT NULL, repository_alias TEXT NOT NULL,
 repository_id INTEGER NOT NULL, commit_sha TEXT NOT NULL, pr_number INTEGER,
 updated_at TEXT NOT NULL,
 PRIMARY KEY(project_id,task_id),
 FOREIGN KEY(project_id,task_id) REFERENCES workboard_tasks(project_id,id) ON DELETE CASCADE
);
"""

_MAX_CONFIG=64*1024
_MAX_BODY=1024*1024
_MAX_MAPPINGS=128
_MAX_DELIVERIES=10000
_ALIAS=re.compile(r"[a-z][a-z0-9-]{0,31}\Z")
_REPO=re.compile(r"[A-Za-z0-9_-]{1,39}/[A-Za-z0-9_.-]{1,100}\Z")
_SECRET=re.compile(r"[a-f0-9]{64}\Z")
_GUID=re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\Z")
_SHA=re.compile(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})\Z")
_CONCLUSIONS=("success","failure","neutral","cancelled","skipped","timed_out","action_required","stale","startup_failure")
_KINDS=("workflow_run","check_run","pull_request","ping")

def _alias(value):
    if not isinstance(value,str) or not _ALIAS.fullmatch(value) or value.startswith(("awb-", "awo-", "awc-", "awq-", "awp-","aws-","tok-","runner-","sk-")):
        raise BoardError(400,"Invalid repository alias")
    return value

def _pairs(items):
    result={}
    for k,v in items:
        if k in result:
            raise ValueError("duplicate key")
        result[k]=v
    return result

def _constant(_):
    raise ValueError("nonfinite number")

def _json_load(raw):
    try:
        value=json.loads(raw.decode("utf-8"),object_pairs_hook=_pairs,parse_constant=_constant)
    except (ValueError,UnicodeError,RecursionError):
        raise BoardError(400,"Invalid webhook JSON") from None
    if not isinstance(value,dict):
        raise BoardError(400,"Webhook JSON must be an object")
    return value

def _positive(value,limit=2**53-1):
    if type(value) is not int or not 1<=value<=limit:
        raise BoardError(400,"Invalid event identifier")
    return value

def _sha(value):
    if not isinstance(value,str) or not _SHA.fullmatch(value):
        raise BoardError(400,"A full commit object id is required")
    return value.lower()

def _time(value):
    if not isinstance(value,str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)",value):
        raise BoardError(400,"Invalid event timestamp")
    try:
        return datetime.fromisoformat(value.replace("Z","+00:00")).astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00","Z")
    except ValueError:
        raise BoardError(400,"Invalid event timestamp") from None

def _branch(value):
    # A branch is inert metadata, never a path/command to open or execute.
    if (isinstance(value,str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.\-/]{0,159}",value)
        and ".." not in value and "//" not in value and not value.endswith(("/",".",".lock"))
        and not re.search(r"(?:awb_|awo_|awc_|awq_|awp_|aws_|tok_|runner_|github_pat_|ghp_|sk-)[A-Za-z0-9_-]+",value,re.I)):
        return value
    return None

def config(board):
    """Read only the fixed operator-owned file alongside the board database.
    No request can choose a local path. File contents are never returned or
    persisted; on POSIX require owner-only permissions and reject symlinks.
    """
    if board._uri:
        return {}
    config_path=Path(board.db_path).absolute().parent/"github-webhooks.json"
    try:
        initial=config_path.lstat()
    except FileNotFoundError:
        return {}
    except OSError:
        raise BoardError(503,"Webhook configuration unavailable") from None
    try:
        if not stat.S_ISREG(initial.st_mode) or config_path.is_symlink():
            raise ValueError()
        if os.name!="nt" and (initial.st_mode&0o077 or initial.st_uid!=os.geteuid()):
            raise ValueError()
        flags=os.O_RDONLY|getattr(os,"O_NOFOLLOW",0)|getattr(os,"O_BINARY",0)
        fd=os.open(config_path,flags)
        with os.fdopen(fd,"rb") as f:
            current=os.fstat(f.fileno())
            if (not stat.S_ISREG(current.st_mode) or
                (initial.st_dev,initial.st_ino)!=(current.st_dev,current.st_ino) or
                (os.name!="nt" and (current.st_mode&0o077 or current.st_uid!=os.geteuid()))):
                raise ValueError()
            raw=f.read(_MAX_CONFIG+1)
        if len(raw)>_MAX_CONFIG:
            raise ValueError()
        value=json.loads(raw.decode("utf-8"),object_pairs_hook=_pairs,parse_constant=_constant)
        if not isinstance(value,dict) or set(value)!={"schema","projects"} or type(value["schema"]) is not int or value["schema"]!=1:
            raise ValueError()
        projects=value["projects"]
        if not isinstance(projects,dict):
            raise ValueError()
        result={}
        secrets_seen=set()
        count=0
        for project,mappings in projects.items():
            _slug(project)
            if not isinstance(mappings,list) or len(mappings)>_MAX_MAPPINGS:
                raise ValueError()
            result[project]={}
            for m in mappings:
                count+=1
                if count>_MAX_MAPPINGS or not isinstance(m,dict) or set(m)!={"alias","repository_id","full_name","secret"}:
                    raise ValueError()
                alias=_alias(m["alias"])
                repo_id=_positive(m["repository_id"])
                name=m["full_name"]
                secret=m["secret"]
                if (not isinstance(name,str) or not _REPO.fullmatch(name) or name.split("/")[-1] in (".","..") or
                    not isinstance(secret,str) or not _SECRET.fullmatch(secret) or secret in secrets_seen or
                    alias in result[project]):
                    raise ValueError()
                secrets_seen.add(secret)
                result[project][alias]={"repository_id":repo_id,"full_name":name.casefold(),"secret":secret}
        return result
    except (OSError,ValueError,UnicodeError,RecursionError,BoardError):
        raise BoardError(503,"Webhook configuration unavailable") from None

def mapping(board,project,alias):
    _slug(project)
    _alias(alias)
    item=config(board).get(project,{}).get(alias)
    if item is None:
        raise BoardError(401,"Webhook authentication failed")
    return item

def normalize(payload,kind,repo):
    repository=payload.get("repository")
    if (not isinstance(repository,dict) or type(repository.get("id")) is not int or
        repository["id"]!=repo["repository_id"] or not isinstance(repository.get("full_name"),str) or
        not _REPO.fullmatch(repository["full_name"]) or repository["full_name"].casefold()!=repo["full_name"]):
        raise BoardError(403,"Webhook repository mapping mismatch")
    if kind=="ping":
        if any(k in payload for k in _KINDS if k!="ping"):
            raise BoardError(400,"Event kind mismatch")
        return {"object_id":_positive(payload.get("hook_id")),"commit_sha":None,"source_at":None,
                "kind":"ping","status":"authenticated_ping"}
    if [k for k in _KINDS if k!="ping" and k in payload]!=[kind]:
        raise BoardError(400,"Event kind mismatch")
    obj=payload[kind]
    action=payload.get("action")
    if not isinstance(obj,dict) or not isinstance(action,str):
        raise BoardError(400,"Invalid event record")
    if kind in ("workflow_run","check_run"):
        if action!="completed":
            return None
        if obj.get("status")!="completed" or obj.get("conclusion") not in _CONCLUSIONS:
            raise BoardError(400,"Invalid completed CI record")
        record={"kind":kind,"object_id":_positive(obj.get("id")),"commit_sha":_sha(obj.get("head_sha")),
                "source_at":_time(obj.get("updated_at" if kind=="workflow_run" else "completed_at")),
                "status":"completed","conclusion":obj["conclusion"]}
        if kind=="workflow_run":
            record.update(run_attempt=_positive(obj.get("run_attempt"),10000),head_branch=_branch(obj.get("head_branch")))
        return record
    if action not in ("opened","reopened","synchronize","closed"):
        return None
    base=obj.get("base")
    head=obj.get("head")
    if not isinstance(base,dict) or not isinstance(head,dict) or not isinstance(base.get("repo"),dict):
        raise BoardError(400,"Invalid pull request record")
    if type(base["repo"].get("id")) is not int or base["repo"]["id"]!=repo["repository_id"]:
        raise BoardError(403,"Pull request base repository mismatch")
    number=_positive(payload.get("number"))
    if type(obj.get("number")) is not int or obj["number"]!=number:
        raise BoardError(400,"Pull request number mismatch")
    merged=obj.get("merged")
    if type(merged) is not bool or obj.get("state")!=("closed" if action=="closed" else "open") or merged and action!="closed":
        raise BoardError(400,"Invalid pull request state")
    return {"kind":"pull_request","object_id":_positive(obj.get("id")),"number":number,
            "commit_sha":_sha(head.get("sha")),"source_at":_time(obj.get("updated_at")),
            "status":"merged" if merged else obj["state"],"head_branch":_branch(head.get("ref"))}

def validate_headers(headers):
    """Check all bounded security-sensitive headers before reading an untrusted body."""
    def header(name):
        values=headers.get_all(name,[])
        if len(values)!=1:
            raise BoardError(400,"Missing or ambiguous webhook header")
        return values[0]
    signature=header("X-Hub-Signature-256")
    if not re.fullmatch("sha256=[a-f0-9]{64}",signature):
        raise BoardError(401,"Webhook authentication failed")
    kind=header("X-GitHub-Event")
    delivery=header("X-GitHub-Delivery").lower()
    if kind not in _KINDS or not _GUID.fullmatch(delivery):
        raise BoardError(400,"Unsupported event kind or delivery id")
    return signature,kind,delivery

def receive(board,project,alias,repo,headers,raw):
    if len(raw)>_MAX_BODY:
        raise BoardError(413,"Webhook body exceeds limit")
    signature,kind,delivery=validate_headers(headers)
    expected="sha256="+hmac.new(repo["secret"].encode("ascii"),raw,hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected,signature):
        raise BoardError(401,"Webhook authentication failed")
    # Parse only after raw-body signature verification; never persist body,
    # arbitrary event text, HMAC, headers or secret.
    payload=_json_load(raw)
    record=normalize(payload,kind,repo)
    if record is None:
        return 202,{"accepted":False,"reason":"Unsupported action","source":"authenticated_delivery"}
    digest=hashlib.sha256(raw).hexdigest()
    with board._tx() as c:
        board._project(c,project)
        # Signed content is not necessarily safe to display. Never retain the
        # exact selected HMAC credential as a commit object ID or branch text,
        # nor any currently stored board lease within the branch label.
        from .oversight import stored_receipts, _SECRET_TEXT
        if record.get("commit_sha")==repo["secret"]:
            raise BoardError(400,"Invalid event identifier")
        branch=record.get("head_branch")
        if branch and (repo["secret"] in branch.casefold() or _SECRET_TEXT.search(branch)
                       or any(r and r in branch for r in stored_receipts(c))):
            record["head_branch"]=None
        existing=c.execute("""SELECT body_digest,delivery_id,repository_id FROM workboard_git_deliveries
           WHERE project_id=? AND repository_alias=? AND delivery_id=?""",(project,alias,delivery)).fetchone()
        if existing and (existing["body_digest"]!=digest or existing["repository_id"]!=repo["repository_id"]):
            raise BoardError(409,"Delivery id conflict")
        replay=existing or c.execute("""SELECT delivery_id FROM workboard_git_deliveries
           WHERE project_id=? AND repository_alias=? AND body_digest=?""",(project,alias,digest)).fetchone()
        if replay:
            return 200,{"accepted":True,"replayed":True,"source":"authenticated_delivery"}
        if c.execute("SELECT COUNT(*) FROM workboard_git_deliveries WHERE project_id=? AND repository_alias=?",
                     (project,alias)).fetchone()[0]>=_MAX_DELIVERIES:
            raise BoardError(429,"Webhook history capacity reached")
        c.execute("""INSERT INTO workboard_git_deliveries VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                  (project,alias,repo["repository_id"],delivery,digest,kind,record["object_id"],record["commit_sha"],
                  record["source_at"],_iso(),_json(record)))
        board._event(c,project,None,"git_delivery_recorded",{"id":"github-webhook","name":"Signed Git delivery","role":"admin"},
                     {"repository_alias":alias,"kind":kind,"object_id":record["object_id"]})
    return 200,{"accepted":True,"replayed":False,"source":"authenticated_delivery"}

def _event_view(row,mappings):
    record=json.loads(row["record"])
    # Old imported metadata is projected without disclosing any exact
    # currently configured HMAC value; audit storage remains unchanged.
    secret=mappings.get(row["repository_alias"],{}).get("secret")
    if secret:
        if record.get("commit_sha")==secret:
            record["commit_sha"]="[REDACTED]"
        if isinstance(record.get("head_branch"),str) and secret in record["head_branch"].casefold():
            record["head_branch"]=None
    return {"repository_alias":row["repository_alias"],"repository_id":row["repository_id"],
            "received_at":row["received_at"],"record":record,
            "source":"github_compatible_signed_delivery"}

def board_api(board,c,project,tail,method,body,principal,now):
    mappings=config(board).get(project,{})
    base={"configured_repositories":sorted(mappings),"provider_live_status":"unknown",
          "proof":"authenticated_deliveries_only","automatic_review":False}
    if not tail and method=="GET":
        rows=c.execute("""SELECT * FROM workboard_git_deliveries WHERE project_id=?
           ORDER BY received_at DESC,delivery_id LIMIT 100""",(project,))
        return {**base,"events":[_event_view(r,mappings) for r in rows]}
    if len(tail)!=1:
        raise BoardError(404,"Route not found")
    task=_id(tail[0])
    board._task(c,project,task)
    if method=="PATCH":
        board._permit(principal,"admin","owner")
        if not isinstance(body,dict) or set(body)-{"repository_alias","commit_sha","pr_number"}:
            raise BoardError(400,"Unexpected task Git link fields")
        alias=_alias(body.get("repository_alias"))
        if alias not in mappings:
            raise BoardError(409,"Repository alias is not configured for this project")
        sha=_sha(body.get("commit_sha"))
        if sha==mappings[alias]["secret"]:
            raise BoardError(400,"Invalid commit object id")
        pr=_positive(body["pr_number"]) if body.get("pr_number") is not None else None
        c.execute("""INSERT INTO workboard_git_task_links VALUES(?,?,?,?,?,?,?)
          ON CONFLICT(project_id,task_id) DO UPDATE SET repository_alias=excluded.repository_alias,
          repository_id=excluded.repository_id,commit_sha=excluded.commit_sha,pr_number=excluded.pr_number,
          updated_at=excluded.updated_at""",(project,task,alias,mappings[alias]["repository_id"],sha,pr,_iso(now)))
        board._event(c,project,task,"git_link_changed",principal)
    elif method!="GET":
        raise BoardError(404,"Route not found")
    link=c.execute("""SELECT repository_alias,repository_id,commit_sha,pr_number,updated_at
        FROM workboard_git_task_links WHERE project_id=? AND task_id=?""",(project,task)).fetchone()
    if not link:
        return {**base,"task_id":task,"link":None,"events":[]}
    linked=dict(link)
    if linked["commit_sha"]==mappings.get(linked["repository_alias"],{}).get("secret"):
        linked["commit_sha"]="[REDACTED]"
    linked["current_config_matches"]=mappings.get(link["repository_alias"],{}).get("repository_id")==link["repository_id"]
    rows=c.execute("""SELECT * FROM workboard_git_deliveries WHERE project_id=? AND repository_alias=?
       AND repository_id=? AND commit_sha=? ORDER BY source_at DESC,received_at DESC,delivery_id LIMIT 100""",
       (project,link["repository_alias"],link["repository_id"],link["commit_sha"]))
    events=[]
    for r in rows:
        event=_event_view(r,mappings)
        if event["record"]["kind"]=="pull_request" and link["pr_number"] is not None and event["record"]["number"]!=link["pr_number"]:
            continue
        events.append(event)
    return {**base,"task_id":task,"link":linked,"events":events}
