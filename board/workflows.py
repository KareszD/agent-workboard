"""Versioned workflow DAGs on existing fenced tasks. Never executes code/models."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import time

from .domain import BoardError, _bool, _decode, _iso, _json, _number, _one_line, _only, _paths, _priority, _text
from .secret_guard import OAUTH_SECRET

WORKFLOW_SCHEMA = """
CREATE TABLE IF NOT EXISTS workboard_workflow_templates (
 project_id TEXT NOT NULL REFERENCES workboard_projects(id) ON DELETE CASCADE,
 id TEXT NOT NULL, version INTEGER NOT NULL CHECK(version BETWEEN 1 AND 100),
 definition TEXT NOT NULL, digest TEXT NOT NULL, actor_id TEXT NOT NULL, created_at TEXT NOT NULL,
 PRIMARY KEY(project_id,id,version)
);
CREATE TABLE IF NOT EXISTS workboard_workflow_runs (
 project_id TEXT NOT NULL REFERENCES workboard_projects(id) ON DELETE CASCADE,
 id TEXT NOT NULL, template_id TEXT NOT NULL, template_version INTEGER NOT NULL,
 definition TEXT NOT NULL, template_digest TEXT NOT NULL, title TEXT NOT NULL, brief TEXT NOT NULL,
 creator_id TEXT NOT NULL, creator_name TEXT NOT NULL,
 request_scope TEXT NOT NULL, request_key_digest TEXT NOT NULL, request_digest TEXT NOT NULL,
 held INTEGER NOT NULL DEFAULT 0 CHECK(held IN (0,1)), hold_reason TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 PRIMARY KEY(project_id,id), UNIQUE(project_id,request_scope,request_key_digest)
);
CREATE INDEX IF NOT EXISTS workboard_workflow_run_project ON workboard_workflow_runs(project_id,created_at,id);
CREATE TABLE IF NOT EXISTS workboard_workflow_steps (
 project_id TEXT NOT NULL, run_id TEXT NOT NULL, step_key TEXT NOT NULL, task_id TEXT NOT NULL,
 role TEXT NOT NULL CHECK(role IN ('work','implement','test','critic','fix','gate')),
 independent_task_ids TEXT NOT NULL DEFAULT '[]',
 attempt INTEGER NOT NULL DEFAULT 1 CHECK(attempt BETWEEN 1 AND 100),
 PRIMARY KEY(project_id,run_id,step_key), UNIQUE(project_id,task_id),
 FOREIGN KEY(project_id,run_id) REFERENCES workboard_workflow_runs(project_id,id) ON DELETE CASCADE,
 FOREIGN KEY(project_id,task_id) REFERENCES workboard_tasks(project_id,id) ON DELETE RESTRICT
);
CREATE TABLE IF NOT EXISTS workboard_workflow_actors (
 id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, task_id TEXT NOT NULL,
 action TEXT NOT NULL CHECK(action IN ('claimed','submitted')), credential_id TEXT NOT NULL,
 member_id TEXT NOT NULL DEFAULT '', credential_kind TEXT NOT NULL, attempt INTEGER NOT NULL, at TEXT NOT NULL,
 FOREIGN KEY(project_id,task_id) REFERENCES workboard_workflow_steps(project_id,task_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS workboard_workflow_actor_task ON workboard_workflow_actors(project_id,task_id,action,id);
"""
MAX_STEPS, MAX_EDGES, MAX_TEMPLATES, MAX_RUNS, MAX_ATTEMPT = 32, 256, 100, 1000, 100
ROLES = ("work", "implement", "test", "critic", "fix", "gate")
BUILTIN_ID = "quality-pipeline"
BUILTIN = {
 "id": BUILTIN_ID, "version": 1, "title": "Quality pipeline",
 "description": "Implement, independently test and critique, address findings, then obtain explicit owner approval.",
 "steps": [
  {"key": "implement", "title": "Implement the change", "role": "implement",
   "description": "Implement requested scope. Record changed files, checkpoint and evidence."},
  {"key": "test", "title": "Test independently", "role": "test", "depends_on": ["implement"],
   "independent_from": ["implement"], "description": "Verify acceptance criteria and report actual checks."},
  {"key": "critic", "title": "Independent critical review", "role": "critic", "depends_on": ["implement"],
   "independent_from": ["implement"], "description": "Assess concrete defects and risks independently."},
  {"key": "fix", "title": "Address verified findings", "role": "fix", "depends_on": ["test","critic"],
   "description": "Resolve verified findings or document why no changes are needed; verify relevant checks."},
  {"key": "owner-approval", "title": "Owner approval", "role": "gate", "depends_on": ["fix"],
   "description": "Explicit human review of the full evidence; approve or request rework."},
 ],
}


def digest(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",",":"),
                                     allow_nan=False).encode("utf-8")).hexdigest()


def ident(value, pattern, message):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise BoardError(400, message)
    return value


def template_id(v):
    return ident(v, r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", "Invalid workflow template id")


def step_key(v):
    return ident(v, r"[a-z][a-z0-9_-]{0,31}", "Invalid workflow step key")


def run_id(v):
    return ident(v, r"wr_[a-f0-9]{32}", "Invalid workflow run id")


def refs(value):
    if not isinstance(value, list) or len(value) > MAX_STEPS:
        raise BoardError(400, "Step references must be a bounded list")
    result = [step_key(x) for x in value]
    if len(set(result)) != len(result):
        raise BoardError(400, "Duplicate step reference")
    return result


def ancestors(key, by_key):
    pending, seen = list(by_key[key]["depends_on"]), set()
    while pending:
        item = pending.pop()
        if item not in seen:
            seen.add(item)
            pending.extend(by_key[item]["depends_on"])
    return seen


def validate_template(body):
    _only(body, {"id","version","title","description","steps"})
    tid = template_id(body.get("id"))
    version = _number(body.get("version"), "version", 1, 100)
    title = _one_line(body.get("title",""), "template title", maximum=100, required=True)
    desc = _text(body.get("description",""), "description", maximum=4000)
    raw = body.get("steps")
    if not isinstance(raw, list) or not 2 <= len(raw) <= MAX_STEPS:
        raise BoardError(400, "Workflow requires 2-32 steps")
    steps, keys = [], set()
    for spec in raw:
        _only(spec, {"key","title","description","role","depends_on","independent_from",
                     "priority","model_hint","touches","routing"})
        key = step_key(spec.get("key"))
        if key in keys:
            raise BoardError(400, "Duplicate workflow step key")
        keys.add(key)
        role, routing = spec.get("role","work"), spec.get("routing","inherit")
        if role not in ROLES or routing not in ("inherit","manual","mixed","any"):
            raise BoardError(400, "Invalid role or template routing; pins belong to created tasks")
        dep, independent = refs(spec.get("depends_on",[])), refs(spec.get("independent_from",[]))
        step = {"key":key, "title":_one_line(spec.get("title",""), "step title", maximum=120, required=True),
                "description":_text(spec.get("description",""), "step description", maximum=8000),
                "role":role, "depends_on":dep, "independent_from":independent,
                "priority":_priority(spec.get("priority","P2")),
                "model_hint":_one_line(spec.get("model_hint",""), "model hint", maximum=100),
                "touches":_paths(spec.get("touches",[])), "routing":routing}
        if role == "gate" and (not dep or independent or step["model_hint"] or step["touches"] or routing!="inherit"):
            raise BoardError(400, "Owner gate needs prerequisites and no worker configuration")
        if role == "critic" and not independent:
            raise BoardError(400, "Critic requires independent_from upstream work steps")
        steps.append(step)
    by_key = {s["key"]:s for s in steps}
    if sum(len(s["depends_on"])+len(s["independent_from"]) for s in steps)>MAX_EDGES:
        raise BoardError(400, "Workflow exceeds dependency/reference limit")
    for s in steps:
        if s["key"] in s["depends_on"] or any(d not in by_key for d in s["depends_on"]):
            raise BoardError(400,"Unknown or self workflow dependency")
        if any(d not in by_key or by_key[d]["role"]=="gate" for d in s["independent_from"]):
            raise BoardError(400,"Independence references must identify work steps")
    remaining, ordered, added = list(steps), [], set()
    while remaining:
        ready = [s for s in remaining if set(s["depends_on"])<=added]
        if not ready:
            raise BoardError(400,"Workflow dependency cycle")
        for s in ready:
            ordered.append(s)
            added.add(s["key"])
            remaining.remove(s)
    for s in steps:
        if not set(s["independent_from"])<=ancestors(s["key"],by_key):
            raise BoardError(400,"Independence references must be transitive prerequisites")
    upstream = {d for s in steps for d in s["depends_on"]}
    leaves = [s for s in steps if s["key"] not in upstream]
    if len(leaves)!=1 or leaves[0]["role"]!="gate":
        raise BoardError(400,"Workflow must end in one explicit owner-approval gate")
    result = {"id":tid,"version":version,"title":title,"description":desc,"steps":ordered}
    if len(_json(result).encode("utf-8"))>256*1024:
        raise BoardError(400,"Workflow definition exceeds 256 KiB")
    return result



def _template_view(definition, builtin=False, at=None):
    return {**definition,"digest":digest(definition),"builtin":builtin,"created_at":at}


def get_template(c, project, tid, version=None):
    tid = template_id(tid)
    version = _number(version,"version",1,100) if version is not None else None
    if tid == BUILTIN_ID:
        if version not in (None,1):
            raise BoardError(404,"Workflow template version not found")
        return _template_view(validate_template(BUILTIN),True)
    sql = "SELECT * FROM workboard_workflow_templates WHERE project_id=? AND id=?"
    params = [project,tid]
    if version is not None:
        sql += " AND version=?"
        params.append(version)
    row = c.execute(sql+" ORDER BY version DESC LIMIT 1",params).fetchone()
    if row is None:
        raise BoardError(404,"Workflow template version not found")
    definition = _decode(row["definition"],{})
    if not secrets.compare_digest(digest(definition),row["digest"]):
        raise BoardError(409,"Workflow template integrity check failed")
    return _template_view(definition,False,row["created_at"])


def template_list(c,project):
    rows = c.execute("""SELECT t.id,t.version FROM workboard_workflow_templates t WHERE project_id=?
                    AND version=(SELECT MAX(version) FROM workboard_workflow_templates
                                 WHERE project_id=t.project_id AND id=t.id) ORDER BY id""",(project,))
    result = [get_template(c,project,BUILTIN_ID)]+[get_template(c,project,r["id"],r["version"]) for r in rows]
    return {"templates":[{k:v for k,v in x.items() if k!="steps"}|{"step_count":len(x["steps"])} for x in result]}


def publish_template(board,c,project,body,principal):
    board._permit(principal,"owner","admin")
    definition=validate_template(body)
    tid,version,sha=definition["id"],definition["version"],digest(definition)
    if tid==BUILTIN_ID:
        raise BoardError(409,"Built-in template is immutable; copy it to a new id")
    old=c.execute("""SELECT digest FROM workboard_workflow_templates WHERE project_id=? AND id=? AND version=?""",
                  (project,tid,version)).fetchone()
    if old:
        if old["digest"]!=sha:
            raise BoardError(409,"Template version already exists with different content")
        return {"template":get_template(c,project,tid,version),"replayed":True}
    latest=c.execute("""SELECT COALESCE(MAX(version),0) FROM workboard_workflow_templates
                       WHERE project_id=? AND id=?""",(project,tid)).fetchone()[0]
    if version!=latest+1:
        raise BoardError(409,"Publish exactly the next template version")
    if latest==0 and c.execute("""SELECT count(DISTINCT id) FROM workboard_workflow_templates
                                  WHERE project_id=?""",(project,)).fetchone()[0]>=MAX_TEMPLATES:
        raise BoardError(409,"Project template limit reached")
    at=_iso()
    c.execute("""INSERT INTO workboard_workflow_templates
              (project_id,id,version,definition,digest,actor_id,created_at) VALUES(?,?,?,?,?,?,?)""",
              (project,tid,version,_json(definition),sha,board._principal_id(principal),at))
    board._event(c,project,None,"workflow_template_published",principal,
                 {"template_id":tid,"version":version,"digest":sha},at)
    return {"template":get_template(c,project,tid,version),"replayed":False}


def run_request(c,project,body,preview):
    fields={"template_id","version","title","brief"}
    if not preview:
        fields |= {"run_key","template_digest"}
    _only(body,fields)
    version=_number(body.get("version"),"version",1,100)
    template=get_template(c,project,body.get("template_id"),version)
    if "template_digest" in body:
        expected=ident(body["template_digest"],r"[a-f0-9]{64}","Invalid template_digest")
        if not secrets.compare_digest(expected,template["digest"]):
            raise BoardError(409,"Workflow template changed; preview the exact version again")
    title=_one_line(body.get("title",template["title"]),"run title",maximum=100,required=True)
    brief=_text(body.get("brief",""),"run brief",maximum=4000)
    key=None if preview else ident(body.get("run_key"),r"[A-Za-z0-9][A-Za-z0-9._-]{7,95}",
                                   "run_key must be an 8-96 character stable local idempotency key")
    if key is not None and OAUTH_SECRET.search(key):
        raise BoardError(400,"run_key must not contain OAuth credentials")
    return template,title,brief,key


def task_draft(step,title,brief):
    description=f"Workflow step: {step['key']} ({step['role']}).\n\n{step['description']}"
    if brief:
        description+=f"\n\nRun brief:\n{brief}"
    if step["role"]=="gate":
        description+="\n\nOwner decision only; no worker can claim this gate."
    return {"title":f"{title}: {step['title']}","description":description,
            "priority":step["priority"],"kind":f"workflow_{step['role']}",
            "model_hint":step["model_hint"],"touches":step["touches"],"owner_hold":step["role"]=="gate"}


def preview_run(c,project,body):
    template,title,brief,_=run_request(c,project,body,True)
    return {"template_id":template["id"],"version":template["version"],"template_digest":template["digest"],
            "title":title,"brief":brief,"step_count":len(template["steps"]),
            "steps":[{**s,"task":task_draft(s,title,brief)} for s in template["steps"]],
            "requires_owner_approval":True,"launches_models":False}


def fetch_run(c,project,rid):
    row=c.execute("SELECT * FROM workboard_workflow_runs WHERE project_id=? AND id=?",
                  (project,run_id(rid))).fetchone()
    if row is None:
        raise BoardError(404,"Workflow run not found")
    return row


def run_definition(run):
    """The durable run must still match its frozen version/digest."""
    try:
        definition=_decode(run["definition"],{})
        if (not isinstance(definition,dict) or definition.get("id")!=run["template_id"]
            or definition.get("version")!=run["template_version"]
            or not secrets.compare_digest(digest(definition),run["template_digest"])):
            raise ValueError("frozen run integrity")
    except (ValueError,TypeError,KeyError):
        raise BoardError(409,"Workflow run definition integrity check failed") from None
    return definition


def run_steps(c,project,rid):
    return {r["step_key"]:r for r in c.execute("""SELECT * FROM workboard_workflow_steps
                                                  WHERE project_id=? AND run_id=?""",(project,rid))}


def projected_rows(board,c,project,now):
    rows=[dict(row) for row in board._rows(c,project)]
    for row in rows:
        if row["status"]=="in_progress" and row["lease_expires"]<=now:
            row.update(status="ready",agent_id=None,worker=None,lease_expires=None,heartbeat=None)
    return rows


def actor_identity(principal):
    kind=principal.get("credential_kind")
    if kind not in ("human","runner"):
        kind="runner" if principal.get("role")=="agent" else "human"
    return str(principal["id"]),str(principal.get("member_id") or ""),kind


def has_human_grants(c):
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auth_credential_grants'").fetchone() is not None


def historical_human_credentials(c, principal):
    """Immutable adopted/issued human links, including revoked credentials.

    This is identity equivalence for audit and independence only, never a
    grant of authentication. Auth binds a credential once and revokes rather
    than reassigns it; paired child runners intentionally remain distinct.
    """
    _,member,kind=actor_identity(principal)
    if not member or kind!="human" or not has_human_grants(c):
        return set()
    return {r[0] for r in c.execute("SELECT token_id FROM auth_credential_grants WHERE member_id=? AND kind='human'",(member,))}


def same_actor(actor,principal,historical=()):
    credential,member,kind=actor_identity(principal)
    return actor["credential_id"]==credential or bool(
        member and kind=="human" and (
            member==actor["member_id"] and actor["credential_kind"]=="human" or
            not actor["member_id"] and actor["credential_id"] in historical))


def record_actor(c,project,task_id,principal,action,at):
    step=c.execute("SELECT attempt FROM workboard_workflow_steps WHERE project_id=? AND task_id=?",
                   (project,task_id)).fetchone()
    if step:
        credential,member,kind=actor_identity(principal)
        c.execute("""INSERT INTO workboard_workflow_actors
                 (project_id,task_id,action,credential_id,member_id,credential_kind,attempt,at)
                 VALUES(?,?,?,?,?,?,?,?)""",
                 (project,task_id,action,credential,member,kind,step["attempt"],at))


def claim_context(c,project,principal):
    """Same read-only blocker set is used by direct, next, compact and wait."""
    rows=c.execute("""SELECT s.*,r.held,t.status AS task_status FROM workboard_workflow_steps s
                       JOIN workboard_workflow_runs r ON r.project_id=s.project_id AND r.id=s.run_id
                       JOIN workboard_tasks t ON t.project_id=s.project_id AND t.id=s.task_id
                       WHERE s.project_id=?""",(project,)).fetchall()
    if not rows:
        return {}
    actors=set()
    historical=set()
    if principal is not None:
        credential,member,kind=actor_identity(principal)
        if member and kind=="human":
            sql="""SELECT DISTINCT task_id FROM workboard_workflow_actors WHERE project_id=?
                   AND (credential_id=? OR (member_id=? AND credential_kind='human'))"""
            params=(project,credential,member)
            if has_human_grants(c):
                sql="""SELECT DISTINCT a.task_id FROM workboard_workflow_actors a WHERE a.project_id=?
                       AND (a.credential_id=? OR (a.member_id=? AND a.credential_kind='human') OR
                            (a.member_id='' AND EXISTS(SELECT 1 FROM auth_credential_grants g
                              WHERE g.token_id=a.credential_id AND g.member_id=? AND g.kind='human')))"""
                params=(project,credential,member,member)
                historical=historical_human_credentials(c,principal)
        else:
            sql="SELECT DISTINCT task_id FROM workboard_workflow_actors WHERE project_id=? AND credential_id=?"
            params=(project,credential)
        actors={r[0] for r in c.execute(sql,params)}
    submissions={r["task_id"]:r for r in c.execute("""
        SELECT a_current.* FROM workboard_workflow_actors a_current JOIN (
          SELECT MAX(a.id) AS submission_id FROM workboard_workflow_actors a
          JOIN workboard_workflow_steps s ON s.project_id=a.project_id AND s.task_id=a.task_id
          WHERE a.project_id=? AND a.action='submitted' AND a.attempt=s.attempt GROUP BY a.task_id
        ) latest ON latest.submission_id=a_current.id
        """,(project,))}
    manager=bool(principal and principal.get("role") in ("admin","owner"))
    result={}
    for s in rows:
        independent=_decode(s["independent_task_ids"],[])
        common=("Owner decision required; workflow gate cannot be claimed" if s["role"]=="gate" else
                "Workflow admission is held" if s["held"] else None)
        reason=common or ("Workflow requires a separate execution credential from referenced upstream work"
                          if set(independent)&actors else None)
        actor=submissions.get(s["task_id"])
        reviewable=bool(manager and s["role"]!="gate" and s["task_status"] in ("review","playtest") and actor)
        result[s["task_id"]]={"run_id":s["run_id"],"step_key":s["step_key"],"role":s["role"],"attempt":s["attempt"],
                             "independent_task_ids":independent,"held":bool(s["held"]),
                             "submission_id":actor["id"] if actor else None,
                             "can_approve":bool(reviewable and not same_actor(actor,principal,historical)),
                             "can_rework":bool(reviewable and s["attempt"]<MAX_ATTEMPT),
                             "common_block":common,"claim_block":reason}
    return result


def validate_task_edit(c,project,task_id,body):
    step=c.execute("SELECT role FROM workboard_workflow_steps WHERE project_id=? AND task_id=?",
                   (project,task_id)).fetchone()
    if not step:
        return
    frozen={"depends_on","kind","feature"}
    if step["role"]=="gate":
        frozen|={"status","owner_hold","touches","model_hint","routing"}
    if frozen&set(body):
        raise BoardError(409,"Workflow graph and gate fields are immutable; use workflow decisions for rework or hold")


def before_task_review(c,project,task_id,action,principal,body):
    """Require the exact current review proof for workflow work only.

    The ordinary non-workflow API remains unchanged. Delayed approval of an
    earlier submission can never approve a later attempt by accident.
    """
    step=c.execute("SELECT role,attempt FROM workboard_workflow_steps WHERE project_id=? AND task_id=?",
                   (project,task_id)).fetchone()
    if not step:
        _only(body,{"note"})
        return
    if step["role"]=="gate":
        raise BoardError(409,"Use the workflow owner-decision endpoint for gates")
    if action not in ("approve","rework"):
        _only(body,{"note"})
        return
    _only(body,{"note","expected_attempt","expected_submission_id"})
    actor=c.execute("""SELECT * FROM workboard_workflow_actors
                      WHERE project_id=? AND task_id=? AND action='submitted' AND attempt=?
                      ORDER BY id DESC LIMIT 1""",(project,task_id,step["attempt"])).fetchone()
    if actor is None:
        raise BoardError(409,"No fenced workflow submission for this attempt")
    if action=="approve" and same_actor(actor,principal,historical_human_credentials(c,principal)):
        raise BoardError(403,"Cannot approve your own workflow submission")
    attempt=_number(body.get("expected_attempt"),"expected_attempt",1,MAX_ATTEMPT)
    submission=_number(body.get("expected_submission_id"),"expected_submission_id",1,999999999999)
    if attempt!=step["attempt"] or submission!=actor["id"]:
        raise BoardError(409,"Workflow review proof changed; inspect current submission")
    if action=="rework" and attempt>=MAX_ATTEMPT:
        raise BoardError(409,"Workflow rework attempt limit reached")


def after_task_rework(c,project,task_id):
    c.execute("""UPDATE workboard_workflow_steps SET attempt=attempt+1
                 WHERE project_id=? AND task_id=?""",(project,task_id))


def gate_actor_conflict(c,project,task_ids,principal):
    if not task_ids:
        return False
    marks=",".join("?" for _ in task_ids)
    rows=c.execute(f"""SELECT credential_id,member_id,credential_kind FROM workboard_workflow_actors
                       WHERE project_id=? AND task_id IN ({marks})""",(project,*task_ids))
    historical=historical_human_credentials(c,principal)
    return any(same_actor(a,principal,historical) for a in rows)



def run_view(board,c,project,run,principal,now,detail=True,projected=None,route_ctx=None):
    definition=run_definition(run)
    by_key={s["key"]:s for s in definition["steps"]}
    mappings=run_steps(c,project,run["id"])
    rows=projected if projected is not None else projected_rows(board,c,project,now)
    tasks={r["id"]:r for r in rows}
    route_ctx=route_ctx if route_ctx is not None else board._route_context(c,project,principal,now)
    steps=[]
    can_manage=board._role(principal) in ("admin","owner")
    for spec in definition["steps"]:
        mapping=mappings.get(spec["key"])
        if mapping is None or mapping["task_id"] not in tasks:
            raise BoardError(409,"Workflow task mapping is incomplete")
        task=tasks[mapping["task_id"]]
        raw=task["status"]
        missing=[tid for tid in _decode(task["depends_on"],[]) if tid not in tasks or tasks[tid]["status"]!="done"]
        blockers,_,_=board._blocked(task,rows)
        routing=board._route_view(route_ctx,task["id"])
        state,decision_allowed,rework_allowed=raw,False,False
        if raw=="ready":
            if run["held"]:
                state="held"
            elif missing:
                state="waiting_dependencies"
            elif spec["role"]=="gate":
                state="awaiting_owner"
                upstream=[mappings[k]["task_id"] for k in ancestors(spec["key"],by_key)]
                decision_allowed=can_manage and not gate_actor_conflict(c,project,upstream,principal)
                rework_allowed=can_manage and mapping["attempt"]<MAX_ATTEMPT
            elif blockers or routing["blocked_by"]:
                state="blocked"
        claim_reason=board._route_claim_error(route_ctx,task["id"]) if raw=="ready" else None
        review=route_ctx["workflows"][task["id"]]
        current={"key":spec["key"],"role":spec["role"],"title":spec["title"],"task_title":task["title"],"task_id":task["id"],
                 "task_status":raw,"state":state,"attempt":mapping["attempt"],"depends_on":spec["depends_on"],
                 "independent_from":spec["independent_from"],"missing_dependencies":missing,
                 "owner_hold":bool(task["owner_hold"]),"routing":routing,"can_decide":decision_allowed,
                 "can_approve":decision_allowed if spec["role"]=="gate" else review["can_approve"],
                 "can_rework":rework_allowed if spec["role"]=="gate" else review["can_rework"],"claim_blocked_by":claim_reason,
                 "can_claim":board._role(principal)!="viewer" and raw=="ready" and not blockers and not claim_reason,
                 "submission_id":route_ctx["workflows"][task["id"]]["submission_id"] if raw in ("review","playtest") else None}
        if detail:
            current.update(description=spec["description"],task_description=task["description"],model_hint=task["model_hint"],
                           worker=task["worker"] if raw=="in_progress" else None,
                           blockers=blockers+routing["blocked_by"] if raw in ("ready","blocked") else [],
                           review_evidence=_decode(task["review_evidence"],None))
        steps.append(current)
    states={s["state"] for s in steps}
    status=("completed" if states=={"done"} else "held" if run["held"] else "running" if "in_progress" in states
            else "awaiting_owner" if states&{"awaiting_owner","review","playtest"} else "ready" if "ready" in states else "blocked")
    result={"id":run["id"],"title":run["title"],"template_id":run["template_id"],
            "template_version":run["template_version"],"template_digest":run["template_digest"],
            "created_by":run["creator_name"],
            "created_by_member_id":run["request_scope"].removeprefix("member:") if run["request_scope"].startswith("member:") else None,
            "created_at":run["created_at"],
            "updated_at":max([run["updated_at"]]+[tasks[m["task_id"]]["updated_at"] for m in mappings.values()]),
            "state":status,"held":bool(run["held"]),"hold_reason":run["hold_reason"],
            "step_count":len(steps),"done_count":sum(s["task_status"]=="done" for s in steps),"can_manage":can_manage}
    if detail:
        result.update(brief=run["brief"],steps=steps)
    return result


def instantiate(board,c,project,body,principal,now):
    board._permit(principal,"owner","admin")
    template,title,brief,key=run_request(c,project,body,False)
    actor=board._principal_id(principal)
    _,member,kind=actor_identity(principal)
    request_scope="member:"+member if member and kind=="human" else "credential:"+actor
    kd=hashlib.sha256(key.encode("ascii")).hexdigest()
    request_digest=digest([template["digest"],title,brief])
    # A legacy creator who explicitly adopts their credential acquires the
    # same durable human scope for retries. Reconcile aliases in this write
    # transaction; do not rewrite historical rows or equate child runners.
    if member and kind=="human" and has_human_grants(c):
        existing_rows=c.execute("""SELECT * FROM workboard_workflow_runs WHERE project_id=?
              AND request_key_digest=? AND (request_scope=? OR request_scope IN (
                SELECT 'credential:'||token_id FROM auth_credential_grants WHERE member_id=? AND kind='human'))
              LIMIT 2""",(project,kd,request_scope,member)).fetchall()
    else:
        existing_rows=c.execute("""SELECT * FROM workboard_workflow_runs WHERE project_id=? AND request_scope=?
                              AND request_key_digest=?""",(project,request_scope,kd)).fetchall()
    if len(existing_rows)>1:
        raise BoardError(409,"run_key has conflicting historical identity receipts")
    existing=existing_rows[0] if existing_rows else None
    if existing is not None:
        if not secrets.compare_digest(existing["request_digest"],request_digest):
            raise BoardError(409,"run_key already used with a different workflow request")
        return {"run":run_view(board,c,project,existing,principal,now),"replayed":True}
    if c.execute("SELECT count(*) FROM workboard_workflow_runs WHERE project_id=?",(project,)).fetchone()[0]>=MAX_RUNS:
        raise BoardError(409,"Project workflow run limit reached")
    rid,at=f"wr_{secrets.token_hex(16)}",_iso(now)
    definition={k:template[k] for k in ("id","version","title","description","steps")}
    c.execute("""INSERT INTO workboard_workflow_runs
                 (project_id,id,template_id,template_version,definition,template_digest,title,brief,
                  creator_id,creator_name,request_scope,request_key_digest,request_digest,created_at,updated_at)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (project,rid,template["id"],template["version"],_json(definition),template["digest"],title,brief,
               actor,principal.get("member_name") or board._principal_name(principal),request_scope,kd,request_digest,at,at))
    ids={}
    for step in template["steps"]:
        draft=task_draft(step,title,brief)
        draft.update(feature=f"workflow:{rid}",depends_on=[ids[d] for d in step["depends_on"]])
        if step["routing"]!="inherit":
            draft["routing"]={"mode":step["routing"]}
        task_id=board._create_task(c,project,draft,principal)["task"]["id"]
        ids[step["key"]]=task_id
        c.execute("""INSERT INTO workboard_workflow_steps
                     (project_id,run_id,step_key,task_id,role,independent_task_ids) VALUES(?,?,?,?,?,?)""",
                  (project,rid,step["key"],task_id,step["role"],_json([ids[d] for d in step["independent_from"]])))
    board._event(c,project,None,"workflow_started",principal,
                 {"run_id":rid,"template_id":template["id"],"version":template["version"],
                  "template_digest":template["digest"],"step_tasks":ids},at)
    return {"run":run_view(board,c,project,fetch_run(c,project,rid),principal,now),"replayed":False}


def hold_run(board,c,project,rid,body,principal,now):
    board._permit(principal,"owner","admin")
    _only(body,{"hold","reason"})
    held=_bool(body.get("hold"),"hold")
    reason=_text(body.get("reason",""),"reason",maximum=2000,required=True)
    row=fetch_run(c,project,rid)
    current=run_view(board,c,project,row,principal,now)
    if current["state"]=="completed":
        raise BoardError(409,"Completed workflow cannot be held or resumed")
    if bool(row["held"])!=held:
        at=_iso(now)
        c.execute("UPDATE workboard_workflow_runs SET held=?,hold_reason=?,updated_at=? WHERE project_id=? AND id=?",
                  (int(held),reason if held else "",at,project,rid))
        board._event(c,project,None,"workflow_held" if held else "workflow_resumed",principal,{"run_id":rid,"reason":reason},at)
    return {"run":run_view(board,c,project,fetch_run(c,project,rid),principal,now)}


def gate_decision(board,c,project,rid,key,body,principal,now):
    board._permit(principal,"owner","admin")
    _only(body,{"decision","note","expected_attempt","rework_step"})
    decision=body.get("decision")
    if decision not in ("approve","rework"):
        raise BoardError(400,"decision must be approve or rework")
    note=_text(body.get("note",""),"note",maximum=8000,required=decision=="rework")
    attempt=_number(body.get("expected_attempt"),"expected_attempt",1,MAX_ATTEMPT)
    run=fetch_run(c,project,rid)
    mappings=run_steps(c,project,rid)
    gate=mappings.get(step_key(key))
    if gate is None:
        raise BoardError(404,"Workflow step not found")
    if gate["role"]!="gate":
        raise BoardError(409,"Use ordinary task review for work steps")
    if gate["attempt"]!=attempt:
        raise BoardError(409,"Workflow gate attempt changed; inspect run")
    task=board._task(c,project,gate["task_id"])
    if task["status"]!="ready" or not task["owner_hold"]:
        raise BoardError(409,"Workflow gate is not awaiting a decision")
    if any(board._task(c,project,tid)["status"]!="done" for tid in _decode(task["depends_on"],[])):
        raise BoardError(409,"Workflow gate prerequisites are not approved")
    definition=run_definition(run)
    by_key={s["key"]:s for s in definition["steps"]}
    upstream=ancestors(key,by_key)
    at=_iso(now)
    if decision=="approve":
        if "rework_step" in body:
            raise BoardError(400,"rework_step valid only for rework")
        if run["held"]:
            raise BoardError(409,"Resume workflow before final owner approval")
        if gate_actor_conflict(c,project,[mappings[k]["task_id"] for k in upstream],principal):
            raise BoardError(403,"Owner gate requires separate reviewer from upstream execution")
        # Gate evidence and its task note are visible to scoped viewers. For
        # mapped humans use stable member identity, never the rotating token
        # id. The separate append-only gate event retains exact credential
        # provenance internally; legacy unmapped identities keep their form.
        public_reviewer=principal
        if principal.get("credential_kind")=="human" and principal.get("member_id"):
            public_reviewer={**principal,"id":principal["member_id"],
                             "name":principal.get("member_name") or "Member"}
        evidence={"decision":{"status":"approved","reviewer":board._principal_name(public_reviewer),
                  "reviewer_id":board._principal_id(public_reviewer),"note":note,"at":at},
                  "workflow":{"run_id":rid,"step_key":key,"attempt":attempt}}
        c.execute("UPDATE workboard_tasks SET status='done',review_evidence=?,updated_at=? WHERE project_id=? AND id=?",
                  (_json(evidence),at,project,task["id"]))
        if note:
            board._comment(c,project,task["id"],public_reviewer,note)
        board._event(c,project,task["id"],"workflow_gate_approved",principal,
                     {"run_id":rid,"step_key":key,"attempt":attempt,"note":note},at)
    else:
        target=step_key(body.get("rework_step"))
        if target not in upstream or by_key[target]["role"]=="gate":
            raise BoardError(400,"Rework must name an upstream work step")
        # Reset target and descendants, never cancel or revoke an active task.
        affected_keys=[s["key"] for s in definition["steps"] if s["key"]==target or target in ancestors(s["key"],by_key)]
        affected={mappings[k]["task_id"] for k in affected_keys}
        all_run_tasks={m["task_id"] for m in mappings.values()}
        for row in board._rows(c,project):
            if row["id"] in affected and row["status"] in ("in_progress","review","playtest"):
                raise BoardError(409,"Rework would reset active or submitted work; finish or park that work first")
            if row["id"] not in all_run_tasks and affected&set(_decode(row["depends_on"],[])):
                raise BoardError(409,"Rework would invalidate external task dependencies; create a follow-up workflow instead")
        if any(mappings[k]["attempt"]>=MAX_ATTEMPT for k in affected_keys):
            raise BoardError(409,"Workflow rework attempt limit reached")
        for k in affected_keys:
            mapping=mappings[k]
            row=board._task(c,project,mapping["task_id"])
            # Preserve checkpoints/history and explicit holds. Existing events
            # retain prior submissions and review decisions; only current proof
            # is cleared because this work must be reviewed again.
            status="ready" if row["status"]=="done" or k==target or mapping["role"]=="gate" else row["status"]
            c.execute("UPDATE workboard_tasks SET status=?,review_evidence=NULL,updated_at=? WHERE project_id=? AND id=?",
                      (status,at,project,row["id"]))
            c.execute("""UPDATE workboard_workflow_steps SET attempt=attempt+1
                         WHERE project_id=? AND run_id=? AND step_key=?""",(project,rid,k))
            board._event(c,project,row["id"],"workflow_step_reopened",principal,
                         {"run_id":rid,"step_key":k,"previous_status":row["status"],
                          "attempt":mapping["attempt"]+1,"note":note},at)
        board._comment(c,project,task["id"],principal,note)
        board._event(c,project,task["id"],"workflow_gate_rework",principal,
                     {"run_id":rid,"step_key":key,"rework_step":target,"reopened":affected_keys,
                      "previous_attempt":attempt,"note":note},at)
    c.execute("UPDATE workboard_workflow_runs SET updated_at=? WHERE project_id=? AND id=?",(at,project,rid))
    return {"run":run_view(board,c,project,fetch_run(c,project,rid),principal,now)}



def queries(query,names):
    if set(query)-names or any(len(v)!=1 for v in query.values()):
        raise BoardError(400,"Invalid or ambiguous workflow query")


def handle(board,c,project,method,tail,query,body,principal,now):
    """Routes beneath /projects/{project}/workflows; caller owns DB fences."""
    if method=="POST" and tail==["preview"]:
        queries(query,set())
        board._permit(principal,"owner","admin")
        return preview_run(c,project,body)
    if tail==["templates"]:
        queries(query,set())
        if method=="GET":
            return template_list(c,project)
        if method=="POST":
            return publish_template(board,c,project,body,principal)
    if method=="GET" and len(tail)==2 and tail[0]=="templates":
        queries(query,{"version"})
        return {"template":get_template(c,project,tail[1],query.get("version",[None])[0])}
    if method=="GET" and len(tail)==3 and tail[0]=="templates" and tail[2]=="versions":
        queries(query,set())
        latest=get_template(c,project,tail[1])
        if latest["builtin"]:
            versions=[{k:latest[k] for k in ("version","digest","created_at")}]
        else:
            versions=[dict(r) for r in c.execute("""SELECT version,digest,created_at FROM workboard_workflow_templates
                                               WHERE project_id=? AND id=? ORDER BY version DESC""",(project,latest["id"]))]
        return {"id":latest["id"],"versions":versions}
    if tail==["runs"]:
        if method=="POST":
            queries(query,set())
            return instantiate(board,c,project,body,principal,now)
        if method=="GET":
            queries(query,{"limit","offset"})
            limit=_number(query.get("limit",["30"])[0],"limit",1,100)
            offset=_number(query.get("offset",["0"])[0],"offset",0,1000000)
            rows=c.execute("""SELECT * FROM workboard_workflow_runs WHERE project_id=?
                          ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?""",(project,limit,offset)).fetchall()
            total=c.execute("SELECT count(*) FROM workboard_workflow_runs WHERE project_id=?",(project,)).fetchone()[0]
            projected=projected_rows(board,c,project,now)
            route_ctx=board._route_context(c,project,principal,now)
            return {"runs":[run_view(board,c,project,r,principal,now,detail=False,projected=projected,route_ctx=route_ctx)
                            for r in rows],"total":total,"limit":limit,"offset":offset}
    if len(tail)>=2 and tail[0]=="runs":
        rid=run_id(tail[1])
        queries(query,set())
        if method=="GET" and len(tail)==2:
            return {"run":run_view(board,c,project,fetch_run(c,project,rid),principal,now)}
        if method=="PATCH" and tail[2:]==["hold"]:
            return hold_run(board,c,project,rid,body,principal,now)
        if method=="POST" and len(tail)==5 and tail[2]=="steps" and tail[4]=="decision":
            return gate_decision(board,c,project,rid,tail[3],body,principal,now)
    raise BoardError(404,"Workflow route not found")
