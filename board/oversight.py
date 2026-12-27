"""Bounded oversight metadata. Never executes providers, fetches URLs or reads host state.

All mutations run inside the domain's existing project transaction. The core
claim path must apply claim_error before issuing any new lease. Read snapshots
are query-only, with clock-based eligibility and explicitly self-reported usage.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from datetime import datetime, timezone

from .domain import BoardError, _iso, _id, _json, _number, _bool, _text
from .secret_guard import contains_oauth_secret

SCHEMA = """
CREATE TABLE IF NOT EXISTS workboard_capabilities (
 project_id TEXT NOT NULL, runner_id TEXT NOT NULL, profile TEXT NOT NULL,
 digest TEXT NOT NULL, reviewed_digest TEXT, updated_at TEXT NOT NULL,
 PRIMARY KEY(project_id,runner_id),
 FOREIGN KEY(project_id,runner_id) REFERENCES workboard_runners(project_id,id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS workboard_requirements (
 project_id TEXT NOT NULL, task_id TEXT NOT NULL, requirements TEXT NOT NULL,
 PRIMARY KEY(project_id,task_id),
 FOREIGN KEY(project_id,task_id) REFERENCES workboard_tasks(project_id,id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS workboard_oversight_policies (
 project_id TEXT NOT NULL REFERENCES workboard_projects(id) ON DELETE CASCADE,
 subject_id TEXT NOT NULL, policy TEXT NOT NULL,
 PRIMARY KEY(project_id,subject_id)
);
CREATE TABLE IF NOT EXISTS workboard_usage_reports (
 project_id TEXT NOT NULL, task_id TEXT NOT NULL, actor_id TEXT NOT NULL,
 subject_id TEXT NOT NULL, report_id TEXT NOT NULL, receipt_digest TEXT NOT NULL,
 fingerprint TEXT NOT NULL, day TEXT NOT NULL, at TEXT NOT NULL,
 input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
 reported_usd_micros INTEGER, provider TEXT NOT NULL, model_tier TEXT NOT NULL,
 PRIMARY KEY(project_id,actor_id,report_id),
 FOREIGN KEY(project_id,task_id) REFERENCES workboard_tasks(project_id,id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS workboard_usage_daily ON workboard_usage_reports(project_id,day,subject_id);
CREATE TABLE IF NOT EXISTS workboard_structured_evidence (
 project_id TEXT NOT NULL, task_id TEXT NOT NULL, actor_id TEXT NOT NULL,
 evidence_id TEXT NOT NULL, receipt_digest TEXT NOT NULL,
 fingerprint TEXT NOT NULL, record TEXT NOT NULL, at TEXT NOT NULL,
 PRIMARY KEY(project_id,actor_id,evidence_id),
 FOREIGN KEY(project_id,task_id) REFERENCES workboard_tasks(project_id,id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS workboard_evidence_task ON workboard_structured_evidence(project_id,task_id,at);
CREATE TABLE IF NOT EXISTS workboard_knowledge_versions (
 project_id TEXT NOT NULL REFERENCES workboard_projects(id) ON DELETE CASCADE,
 name TEXT NOT NULL, version INTEGER NOT NULL, kind TEXT NOT NULL,
 content TEXT NOT NULL, digest TEXT NOT NULL, at TEXT NOT NULL,
 PRIMARY KEY(project_id,name,version)
);
"""

_TIERS = ("basic", "standard", "advanced")
_GPUS = ("cpu", "integrated", "discrete", "high-vram")
_LANGS = ("python", "javascript", "typescript", "go", "rust", "java", "kotlin", "c", "cpp", "csharp",
          "ruby", "php", "swift", "bash", "powershell", "sql", "html", "css", "gdscript", "lua", "other")
_TOOLS = ("git", "python", "node", "docker", "cmake", "godot", "blender", "ffmpeg", "browser",
          "pytest", "unittest", "npm", "pnpm", "bun", "cargo", "gradle", "maven", "dotnet", "cuda", "other")
_PROVIDERS = ("openai", "anthropic", "google", "xai", "local", "other", "unknown")
_MAX_REPORTS_PER_PROJECT_DAY = 10000
_MAX_EVIDENCE_PER_TASK = 100
_MAX_KNOWLEDGE_NAMES = 50
_MAX_KNOWLEDGE_VERSIONS = 100
_ALIAS = re.compile(r"[a-z][a-z0-9-]{0,31}\Z")
_ID = re.compile(r"[a-z][a-z0-9-]{2,63}\Z")
_CREDENTIAL = re.compile(r"tok_[a-f0-9]{24}\Z")
_MEMBER = re.compile(r"member_[a-f0-9]{32}\Z")

# Format-based protection is not a universal credential scanner.
# No preceding word boundary: concatenated credentials must also be caught.
_SECRET_TEXT = re.compile(
    r"(?i)(?:awb_|aws_|awp_|awo_|awc_|awq_|gh[pousr]_|github_pat_)[A-Za-z0-9_-]{12,}"
    r"|sk-[A-Za-z0-9_-]{12,}|-----BEGIN [^-]{0,40}PRIVATE KEY-----"
    r"|(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])"
)

def stored_receipts(c):
    # Guard all currently stored receipts, including stale non-reaped leases;
    # never return these from a public API, log them, or persist the scan.
    return tuple(r[0] for r in c.execute("""SELECT lease_id FROM workboard_tasks
       WHERE status='in_progress' AND lease_id IS NOT NULL AND lease_id!=''"""))

def reject_visible_secrets(value, receipts):
    encoded=_json(value)
    if _SECRET_TEXT.search(encoded) or any(r and r in encoded for r in receipts):
        raise BoardError(400,"Metadata must not contain credentials or lease receipts")

def public_value(value, receipts):
    """Redact old imported visible metadata without modifying raw audit rows."""
    if isinstance(value,str):
        for receipt in receipts:
            if receipt and receipt in value:
                value=value.replace(receipt,"[REDACTED]")
        return _SECRET_TEXT.sub("[REDACTED]",value)
    if isinstance(value,dict):
        return {k:public_value(v,receipts) for k,v in value.items()
                if public_value(k,receipts)==k}
    if isinstance(value,(list,tuple)):
        return [public_value(v,receipts) for v in value]
    return value


def _strict(body, fields):
    if not isinstance(body, dict) or set(body) - fields:
        raise BoardError(400, "Unexpected oversight fields")

def _enum(value, allowed, label):
    if not isinstance(value, str) or value not in allowed:
        raise BoardError(400, f"Invalid {label}")
    return value

def _enum_list(value, allowed, label):
    if not isinstance(value, list) or len(value) > len(allowed):
        raise BoardError(400, f"Invalid {label} list")
    return sorted(set(_enum(v, allowed, label) for v in value))

def _alias(value, label="alias"):
    if not isinstance(value, str) or not _ALIAS.fullmatch(value) or value.startswith(("awb-", "awo-", "awc-", "awq-", "awp-", "aws-", "tok-", "runner-", "sk-")):
        raise BoardError(400, f"Invalid {label}; use a short nonsecret label")
    return value

def _record_id(value):
    if not isinstance(value, str) or not _ID.fullmatch(value) or value.startswith(("awb-", "awo-", "awc-", "awq-", "awp-", "aws-", "tok-", "runner-", "sk-")):
        raise BoardError(400, "Invalid record id")
    return value

def _label(value, label, maximum=200):
    value = _text(value, label, maximum=maximum, required=True)
    # This is intended for short human summaries, not paths, URLs, credentials or logs.
    if (re.search(r"[\\/:@\r\n\t]", value) or re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", value)
            or (_SECRET_TEXT.search(value) or re.search(r"(?i)(?:tok_|runner_)[A-Za-z0-9_-]+",value))):
        raise BoardError(400, f"{label} must be a nonsecret summary without paths or addresses")
    return value

def _hash(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()

def _day(now):
    return datetime.fromtimestamp(now, timezone.utc).date().isoformat()

def profile(body):
    _strict(body, {"languages","tools","gpu_class","model_tiers","repositories"})
    repos = body.get("repositories", [])
    if not isinstance(repos, list) or len(repos) > 20:
        raise BoardError(400, "Invalid repository alias list")
    return {"languages":_enum_list(body.get("languages", []), _LANGS, "language"),
            "tools":_enum_list(body.get("tools", []), _TOOLS, "tool"),
            "gpu_class":_enum(body.get("gpu_class","cpu"), _GPUS, "GPU class"),
            "model_tiers":_enum_list(body.get("model_tiers", []), _TIERS, "model tier"),
            "repositories":sorted(set(_alias(v, "repository alias") for v in repos))}

def requirements(body):
    _strict(body, {"languages","tools","min_gpu","min_tier","max_tier","repository","owner_reviewed","reserve_tokens","reserve_usd_micros"})
    min_tier = body.get("min_tier")
    max_tier = body.get("max_tier")
    min_gpu = body.get("min_gpu")
    repo = body.get("repository")
    if min_tier is not None:
        _enum(min_tier,_TIERS,"minimum model tier")
    if max_tier is not None:
        _enum(max_tier,_TIERS,"maximum model tier")
    if min_tier is not None and max_tier is not None and _TIERS.index(min_tier)>_TIERS.index(max_tier):
        raise BoardError(400,"Model tier interval is empty")
    if min_gpu is not None:
        _enum(min_gpu,_GPUS,"minimum GPU class")
    return {"languages":_enum_list(body.get("languages",[]),_LANGS,"language"),
            "tools":_enum_list(body.get("tools",[]),_TOOLS,"tool"),
            "min_gpu":min_gpu,"min_tier":min_tier,"max_tier":max_tier,
            "repository":_alias(repo,"repository alias") if repo is not None else None,
            "owner_reviewed":_bool(body.get("owner_reviewed",False),"owner_reviewed"),
            "reserve_tokens":_number(body.get("reserve_tokens",0),"reserve_tokens",0,10**9),
            "reserve_usd_micros":_number(body.get("reserve_usd_micros",0),"reserve_usd_micros",0,10**9)}

def nonempty(req):
    return bool(req and any(req.values()))

def needs_cap(req):
    return bool(req and any(v for k,v in req.items() if k not in ("reserve_tokens","reserve_usd_micros")))

def compatible(cap, req):
    if not needs_cap(req):
        tiers=cap["profile"]["model_tiers"] if cap else []
        return None,next((t for t in _TIERS if t in tiers),None)
    if cap is None:
        return "Task requires a registered runner with a capability profile", None
    p=cap["profile"]
    if req["owner_reviewed"] and not cap["owner_reviewed"]:
        return "Capability profile has not been owner-reviewed", None
    if not set(req["languages"]).issubset(p["languages"]):
        return "Runner lacks required reported languages", None
    if not set(req["tools"]).issubset(p["tools"]):
        return "Runner lacks required reported tools", None
    if req["min_gpu"] and _GPUS.index(p["gpu_class"]) < _GPUS.index(req["min_gpu"]):
        return "Runner lacks required reported GPU class", None
    if req["repository"] and req["repository"] not in p["repositories"]:
        return "Runner lacks required repository alias", None
    lo=_TIERS.index(req["min_tier"]) if req["min_tier"] else 0
    hi=_TIERS.index(req["max_tier"]) if req["max_tier"] else len(_TIERS)-1
    tiers=[t for t in _TIERS[lo:hi+1] if t in p["model_tiers"]]
    if (req["min_tier"] or req["max_tier"]) and not tiers:
        return "Runner has no eligible reported model tier", None
    return None, tiers[0] if tiers else None

def set_requirements(board,c,project,task,body,principal,now):
    board._permit(principal,"admin","owner")
    row=board._task(c,project,task)
    if row["status"] not in ("ready","blocked"):
        raise BoardError(409,"Only ready or blocked tasks can change requirements")
    req=requirements(body)
    if nonempty(req):
        c.execute("""INSERT INTO workboard_requirements(project_id,task_id,requirements) VALUES(?,?,?)
          ON CONFLICT(project_id,task_id) DO UPDATE SET requirements=excluded.requirements""",
          (project,task,_json(req)))
    else:
        c.execute("DELETE FROM workboard_requirements WHERE project_id=? AND task_id=?",(project,task))
    board._event(c,project,task,"requirements_changed",principal)
    return req

def subject_for_credential(c,project,credential):
    """Map persisted credential grants, never names or request-supplied member ids.
    Legacy credentials remain independent subjects; old ledger rows stay immutable.
    Revoked grants remain useful for historical attribution (not authorization).
    """
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auth_credential_grants'").fetchone():
        row=c.execute("SELECT member_id FROM auth_credential_grants WHERE token_id=?",(credential,)).fetchone()
        if row and isinstance(row[0],str) and _MEMBER.fullmatch(row[0]):
            return row[0]
    return credential

def policy(body):
    _strict(body, {"max_active","daily_reported_tokens","daily_reported_usd_micros"})
    bounds={"max_active":128,"daily_reported_tokens":10**12,"daily_reported_usd_micros":10**12}
    return {k:(_number(body[k],k,0,bounds[k]) if body.get(k) is not None else None) for k in bounds}

def _usage_totals(c,project,day):
    sums={}
    credentials={}
    for r in c.execute("""SELECT actor_id,subject_id,COUNT(*) AS n,COALESCE(SUM(input_tokens+output_tokens),0) AS tokens,
        COALESCE(SUM(reported_usd_micros),0) AS cost,
        SUM(CASE WHEN reported_usd_micros IS NULL THEN 1 ELSE 0 END) AS unknown_cost
        FROM workboard_usage_reports WHERE project_id=? AND day=? GROUP BY actor_id,subject_id""",(project,day)):
        # Member adoption cannot reset already-reported daily usage. A mapped
        # report retains its original subject if the grant later disappears.
        current=subject_for_credential(c,project,r["actor_id"])
        subject=r["subject_id"] if _MEMBER.fullmatch(r["subject_id"]) else current
        dest=sums.setdefault(subject,{"reports":0,"tokens":0,"reported_usd_micros":0,"unknown_cost_reports":0})
        actor=credentials.setdefault(r["actor_id"],dict.fromkeys(dest,0))
        for name,value in (("reports",r["n"]),("tokens",r["tokens"]),("reported_usd_micros",r["cost"]),
                           ("unknown_cost_reports",r["unknown_cost"])):
            dest[name]+=value
            actor[name]+=value
    fields=("reports","tokens","reported_usd_micros","unknown_cost_reports")
    sums["*"]={k:sum(v[k] for v in sums.values()) for k in fields}
    return sums,credentials

def context(c,project,principal,now):
    caps={r["runner_id"]:{"profile":json.loads(r["profile"]),
                          "owner_reviewed":r["digest"]==r["reviewed_digest"],
                          "digest":r["digest"],"updated_at":r["updated_at"],"source":"self_reported"}
          for r in c.execute("SELECT * FROM workboard_capabilities WHERE project_id=?",(project,))}
    reqs={r["task_id"]:json.loads(r["requirements"])
          for r in c.execute("SELECT * FROM workboard_requirements WHERE project_id=?",(project,))}
    policies={r["subject_id"]:json.loads(r["policy"])
              for r in c.execute("SELECT * FROM workboard_oversight_policies WHERE project_id=?",(project,))}
    # A legacy human credential's cap becomes an additional member-wide
    # cap on explicit identity adoption. Historical revoked grants still
    # establish immutable audit linkage, not authority to authenticate.
    inherited={}
    inherited_owner={}
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auth_credential_grants'").fetchone():
        for r in c.execute("""SELECT g.token_id,g.member_id
             FROM auth_credential_grants g JOIN auth_tokens t ON t.id=g.token_id
             WHERE g.kind='human' AND t.project=? AND t.role IN ('owner','agent')
             ORDER BY g.token_id""",(project,)):
            if r["token_id"] in policies and _MEMBER.fullmatch(r["member_id"]):
                inherited.setdefault(r["member_id"],[]).append(r["token_id"])
                inherited_owner[r["token_id"]]=r["member_id"]
    active=Counter()
    credential_active=Counter()
    reserve={}
    credential_reserve={}
    def add_reservation(store,key,task):
        req=reqs.get(task,{})
        dest=store.setdefault(key,{"tokens":0,"usd_micros":0})
        dest["tokens"]+=req.get("reserve_tokens",0)
        dest["usd_micros"]+=req.get("reserve_usd_micros",0)
    for r in c.execute("""SELECT id,agent_id FROM workboard_tasks WHERE project_id=? AND status='in_progress'
        AND lease_expires>?""",(project,now)):
        subject=subject_for_credential(c,project,r["agent_id"])
        active[subject]+=1
        credential_active[r["agent_id"]]+=1
        add_reservation(reserve,subject,r["id"])
        add_reservation(reserve,"*",r["id"])
        add_reservation(credential_reserve,r["agent_id"],r["id"])
    active["*"]=sum(active.values())
    sums,credential_usage=_usage_totals(c,project,_day(now))
    credentials={r["id"]:r["credential_id"]
                 for r in c.execute("SELECT id,credential_id FROM workboard_runners WHERE project_id=?",(project,))}
    subjects={rid:subject_for_credential(c,project,credential) for rid,credential in credentials.items()}
    # Existing workflow claim_context handles direct credential independence.
    # Registered runners are either paired runner children or legacy agents,
    # never human credentials. Project the same distinct actor/task relation
    # once for recommendations instead of invoking a full workflow query per runner.
    runner_work={rid:set() for rid in credentials}
    for r in c.execute("""SELECT DISTINCT r.id,a.task_id
         FROM workboard_runners r JOIN workboard_workflow_actors a
         ON a.project_id=r.project_id AND a.credential_id=r.credential_id
         WHERE r.project_id=?""",(project,)):
        runner_work[r["id"]].add(r["task_id"])
    visible_receipts=stored_receipts(c) if reqs else ()
    public_requirements={task:public_value(req,visible_receipts) for task,req in reqs.items()}
    return {"caps":caps,"requirements":reqs,"public_requirements":public_requirements,
            "policies":policies,"active":dict(active),"usage":sums,
            "reserve":reserve,"credential_active":dict(credential_active),"credential_usage":credential_usage,
            "inherited":inherited,"inherited_owner":inherited_owner,
            "credential_reserve":credential_reserve,"runner_credentials":credentials,"runner_subjects":subjects,
            "runner_workflow_actors":runner_work,
            "subject":subject_for_credential(c,project,principal["id"]) if principal else None,
            "credential":principal["id"] if principal else None,"day":_day(now)}

def budget_error(ov,subject,credential=None,task=None):
    req=ov["requirements"].get(task,{})
    # Intersection of project, member and inherited historical human caps.
    # Rotation and pairing do not reset limits or their usage/reservations.
    for key in dict.fromkeys(("*",subject,credential,*ov["inherited"].get(subject,[]))):
        p=ov["policies"].get(key)
        if p is None:
            continue
        label="Project" if key=="*" else "Member or credential"
        inherited_member=ov["inherited_owner"].get(key)
        legacy=key==credential and credential!=subject and not inherited_member
        basis=inherited_member or key
        usage=ov["credential_usage" if legacy else "usage"].get(basis,{})
        reserve=ov["credential_reserve" if legacy else "reserve"].get(basis,{})
        if p["max_active"] is not None and ov["credential_active" if legacy else "active"].get(basis,0)>=p["max_active"]:
            return f"{label} active-lease limit reached"
        # Declared estimates are conservative in-flight reservations. Actual
        # reports are counted separately, even if they overlap an estimate.
        # Neither an estimate nor a reported total is a provider spending cap.
        for limit,actual,held,new,label_unit in (
            ("daily_reported_tokens","tokens","tokens","reserve_tokens","reported-token"),
            ("daily_reported_usd_micros","reported_usd_micros","usd_micros","reserve_usd_micros","reported-cost"),
        ):
            cap=p[limit]
            used=usage.get(actual,0)+reserve.get(held,0)
            if cap is not None and (used>=cap or used+req.get(new,0)>cap):
                return f"{label} daily {label_unit} limit or declared reservation reached"
    return None

def claim_error(ctx,task):
    ov=ctx["oversight"]
    selected=ctx["selected"]
    cap=ov["caps"].get(selected["id"]) if selected else None
    err,_=compatible(cap,ov["requirements"].get(task))
    return err or budget_error(ov,ov["subject"],ov["credential"],task)

def recommended(ctx,task,route):
    ov=ctx["oversight"]
    req=ov["requirements"].get(task)
    workflow=ctx.get("workflows",{}).get(task)
    if route["mode"]=="manual" or (workflow and workflow["common_block"]):
        return []
    choices=[]
    for rid,r in ctx["registry"].items():
        if route["mode"]=="pinned" and route["runner_id"]!=rid:
            continue
        if r["status"]!="ready" or r["active_task_id"] is not None:
            continue
        # On the member-aware foundation, consult its actual two-sided sharing
        # gate rather than duplicating or weakening it. Fail closed if its
        # request context has not been plumbed into the staged merge.
        if r.get("member_id") is not None:
            from .domain import Board
            sharing=getattr(Board,"_shared_request_allowed",None)
            if (not callable(sharing) or "requesters" not in ctx or "active_request_members" not in ctx
                or not sharing(r,ctx["requesters"].get(task),ctx["active_request_members"])):
                continue
        if workflow and set(workflow["independent_task_ids"]) & ov["runner_workflow_actors"].get(rid,set()):
            continue
        cap=ov["caps"].get(rid)
        err,tier=compatible(cap,req)
        if err or budget_error(ov,ov["runner_subjects"].get(rid),ov["runner_credentials"].get(rid),task):
            continue
        choices.append({"runner_id":rid,"model_tier":tier,"source":"reported_capabilities"})
    return sorted(choices,key=lambda r:(_TIERS.index(r["model_tier"]) if r["model_tier"] else len(_TIERS),r["runner_id"]))

def model_advice(c, project, task, ctx, candidates, row):
    """Read-only advisory, not a dispatch or provider pricing decision."""
    known = [r for r in candidates if r["model_tier"] in _TIERS]
    base = known[0] if known else None
    out = {"cheapest_reported_tier": base, "escalation": None,
           "basis": "ordinal_reported_tier_not_provider_price",
           "local_authorization_required": True, "automatic_switch": False}
    ov = ctx["oversight"]
    req = ov["requirements"].get(task) or {}
    p = ov["policies"].get("*") or {}
    # No implied escalation authority from a difficulty alone. Require an
    # explicit owner maximum tier and bounded project token/cost admission,
    # nonzero task estimates, and known reported costs for the current UTC day.
    if (base is None or row["status"] != "ready" or not req.get("max_tier")
            or not all(p.get(k) for k in ("daily_reported_tokens", "daily_reported_usd_micros"))
            or not req.get("reserve_tokens") or not req.get("reserve_usd_micros")
            or ov["usage"].get("*", {}).get("unknown_cost_reports", 0)):
        return out
    reworks = c.execute("""SELECT count(*) FROM workboard_events WHERE project_id=? AND task_id=?
                         AND type='rework_requested'""", (project, task)).fetchone()[0]
    reason = "documented_repeated_rework" if reworks >= 2 else "documented_D3_difficulty" if row["model_hint"] == "D3" else None
    if reason is None:
        return out
    low = _TIERS.index(base["model_tier"])
    high = _TIERS.index(req["max_tier"])
    options = []
    # Only candidates that passed unchanged route, scope, capability and
    # budget checks; no retry on failed gates and no new provider call.
    for candidate in known:
        rid = candidate["runner_id"]
        advertised = ov["caps"][rid]["profile"]["model_tiers"]
        for tier in _TIERS[low+1:high+1]:
            if tier in advertised:
                options.append((tier, rid))
    if options:
        tier, rid = min(options, key=lambda x: (_TIERS.index(x[0]), x[1]))
        out["escalation"] = {"runner_id":rid, "model_tier":tier, "reason":reason,
                             "status":"owner_review_and_explicit_local_authorization_required"}
    return out

def _policy_view(board,c,project,principal,now,*,ov=None):
    ov=context(c,project,principal,now) if ov is None else ov
    keys=["*"]
    if board._role(principal) in ("admin","owner"):
        keys+=sorted((set(ov["policies"])|set(ov["usage"])|set(ov["active"])|set(ov["inherited"]))-{"*"})
    elif board._role(principal)=="agent":
        keys.append(ov["subject"])
        # Stable member view does not disclose predecessor credential IDs.
        # A non-inherited exact credential policy (legacy compatibility)
        # remains visible only to that credential.
        if ov["credential"] in ov["policies"] and ov["credential"] not in ov["inherited_owner"]:
            keys.append(ov["credential"])
    keys=list(dict.fromkeys(keys))
    views=[_subject_view(ov,k) for k in keys]
    if board._role(principal)=="agent":
        for v in views:
            if "effective_policy" in v:
                v["policy"]=v["effective_policy"]
                v["policy_basis"]="effective_member_intersection"
    return {"day_utc":ov["day"],"provider_quota":"unknown","cost_basis":"self_reported_only",
            "limits_apply_to":"new_board_claims_only",
            "reservation_basis":"owner_declared_active_task_estimates",
            "subjects":views}

def _subject_view(ov,k):
    inherited_member=ov["inherited_owner"].get(k)
    basis=inherited_member or k
    legacy=not inherited_member and k!="*" and k not in ov["active"] and k not in ov["usage"] and _CREDENTIAL.fullmatch(k)
    # Inherited policy rows intentionally repeat member aggregate figures;
    # callers must not sum subject rows. Provenance stays explicit.
    result={"subject_id":k,"policy":ov["policies"].get(k,policy({})),
            "active":ov["credential_active" if legacy else "active"].get(basis,0),
            "reserved":ov["credential_reserve" if legacy else "reserve"].get(basis,{"tokens":0,"usd_micros":0}),
            **ov["credential_usage" if legacy else "usage"].get(basis,{"reports":0,"tokens":0,"reported_usd_micros":0,"unknown_cost_reports":0})}
    if inherited_member:
        result.update(inherited_member_id=inherited_member,limit_basis="inherited_member_aggregate")
    inherited=ov["inherited"].get(k,[])
    if inherited:
        limits=[result["policy"],*(ov["policies"][key] for key in inherited)]
        effective={}
        for field in result["policy"]:
            values=[limit[field] for limit in limits if limit[field] is not None]
            effective[field]=min(values) if values else None
        result.update(effective_policy=effective,inherited_policy_count=len(inherited))
    return result

def _report_usage(board,c,project,task,body,principal,now):
    board._permit(principal,"admin","owner","agent")
    _strict(body,{"report_id","lease_id","runner_id","provider","model_tier","input_tokens","output_tokens",
                  "reported_usd_micros"})
    rid=_record_id(body.get("report_id"))
    actor=board._principal_id(principal)
    vals={"input_tokens":_number(body.get("input_tokens"),"input_tokens",0,10**9),
          "output_tokens":_number(body.get("output_tokens"),"output_tokens",0,10**9),
          "reported_usd_micros":_number(body["reported_usd_micros"],"reported_usd_micros",0,10**9)
          if body.get("reported_usd_micros") is not None else None,
          "provider":_enum(body.get("provider"),_PROVIDERS,"provider"),
          "model_tier":_enum(body.get("model_tier"),_TIERS,"model tier")}
    return _insert_fenced(board,c,project,task,body,principal,now,"usage",rid,vals)

def _evidence_record(body):
    if not isinstance(body,dict):
        raise BoardError(400,"Evidence must be an object")
    kind=_enum(body.get("kind"),("test","commit","pr","artifact","summary"),"evidence kind")
    fields={"test":{"passed","failed","skipped","label"},"commit":{"repository","sha"},
            "pr":{"repository","number","status"},"artifact":{"label","media_type","sha256"},
            "summary":{"label"}}[kind]
    _strict(body,{"kind"}|fields)
    out={"kind":kind}
    if "label" in fields:
        out["label"]=_label(body.get("label"),"label")
    if kind=="test":
        out.update({k:_number(body.get(k,0),k,0,10**6) for k in ("passed","failed","skipped")})
    if "repository" in fields:
        out["repository"]=_alias(body.get("repository"),"repository alias")
    if kind=="commit":
        sha=body.get("sha")
        if not isinstance(sha,str) or not re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}",sha):
            raise BoardError(400,"Expected full Git commit object id")
        out["sha"]=sha.lower()
    if kind=="pr":
        out["number"]=_number(body.get("number"),"PR number",1,10**9)
        out["status"]=_enum(body.get("status"),("open","closed","merged","unknown"),"PR status")
    if kind=="artifact":
        sha=body.get("sha256")
        if not isinstance(sha,str) or not re.fullmatch("[a-f0-9]{64}",sha):
            raise BoardError(400,"Expected SHA-256 digest")
        out.update(sha256=sha,media_type=_enum(body.get("media_type"),("image","log","document","other"),"media type"))
    return out

def _insert_fenced(board,c,project,task,body,principal,now,kind,rid,record):
    actor=board._principal_id(principal)
    receipt=body.get("lease_id")
    if not isinstance(receipt,str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}",receipt):
        raise BoardError(400,"A valid lease_id is required")
    runner=body.get("runner_id")
    if runner is not None:
        board._runner_id(runner)
    digest=board._lease_digest(receipt)
    fingerprint=_hash([task,runner,record])
    table,idcol=("workboard_usage_reports","report_id") if kind=="usage" else ("workboard_structured_evidence","evidence_id")
    existing=c.execute(f"SELECT receipt_digest,fingerprint,at FROM {table} WHERE project_id=? AND actor_id=? AND {idcol}=?",
                       (project,actor,rid)).fetchone()
    if existing is not None:
        if existing["receipt_digest"]!=digest or existing["fingerprint"]!=fingerprint:
            raise BoardError(409,"Record id already used for a different fenced report")
        return {"id":rid,"at":existing["at"],"source":"self_reported","replayed":True}
    row=board._task(c,project,task)
    board._assert_lease(row,body,principal,now)
    board._assert_runner_claim(c,project,row,runner)
    at=_iso(now)
    if kind=="usage":
        day=_day(now)
        if c.execute("SELECT count(*) FROM workboard_usage_reports WHERE project_id=? AND day=?",(project,day)).fetchone()[0]>=_MAX_REPORTS_PER_PROJECT_DAY:
            raise BoardError(429,"Daily usage report capacity reached")
        c.execute("""INSERT INTO workboard_usage_reports(project_id,task_id,actor_id,subject_id,report_id,
          receipt_digest,fingerprint,day,at,input_tokens,output_tokens,reported_usd_micros,provider,model_tier)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
          (project,task,actor,subject_for_credential(c,project,actor),rid,digest,fingerprint,day,at,*record.values()))
    else:
        if c.execute("SELECT count(*) FROM workboard_structured_evidence WHERE project_id=? AND task_id=?",(project,task)).fetchone()[0]>=_MAX_EVIDENCE_PER_TASK:
            raise BoardError(429,"Task evidence capacity reached")
        c.execute("""INSERT INTO workboard_structured_evidence
          (project_id,task_id,actor_id,evidence_id,receipt_digest,fingerprint,record,at) VALUES(?,?,?,?,?,?,?,?)""",
          (project,task,actor,rid,digest,fingerprint,_json(record),at))
    board._event(c,project,task,kind+"_reported",principal,{"id":rid},at)
    return {"id":rid,"at":at,"source":"self_reported","replayed":False}

def _health(board,c,project,principal,now):
    rows=[dict(r) for r in board._rows(c,project)]
    stale=[r["id"] for r in rows if r["status"]=="in_progress" and r["lease_expires"]<=now]
    idle=[r["id"] for r in rows if r["status"]=="in_progress" and r["lease_expires"]>now and now-r["heartbeat"]>300]
    for r in rows:
        if r["id"] in stale:
            r.update(status="ready")
    ctx=board._route_context(c,project,principal,now)
    blocked=[]
    for r in rows:
        if r["status"] not in ("ready","blocked"):
            continue
        reasons=board._blocked(r,rows)[0]
        route=board._route_view(ctx,r["id"])
        reasons+=route.get("blocked_by",[])
        # Existing route view already includes capability, budget and
        # workflow admission blockers. Do not query or duplicate it again.
        if reasons:
            blocked.append({"id":r["id"],"reasons":list(dict.fromkeys(reasons))[:8]})
    repeats=[{"id":r["task_id"],"count":r["n"]} for r in c.execute("""SELECT task_id,count(*) AS n
        FROM workboard_events WHERE project_id=? AND task_id IS NOT NULL AND type IN ('lease_expired','rework_requested')
        GROUP BY task_id HAVING n>=2 ORDER BY n DESC,task_id LIMIT 100""",(project,))]
    approvals=[r["id"] for r in rows if r["status"] in ("review","playtest")]
    return {"stale_lease_count":len(stale),"stale_leases":stale[:100],"quiet_active_count":len(idle),
            "quiet_active_leases":idle[:100],"blocked_count":len(blocked),"blocked":blocked[:100],
            "approval_count":len(approvals),"approval_tasks":approvals[:100],
            "repeated_rework_or_expiry":repeats,"quiet_active_seconds":300,
            "runner_states":dict(Counter(r["status"] for r in ctx["registry"].values())),
            "policy":_policy_view(board,c,project,principal,now,ov=ctx["oversight"])}

def _knowledge(c,project,tail,method,body,board,principal,now):
    if tail==["knowledge"] and method=="GET":
        return {"packs":[dict(r) for r in c.execute("""SELECT k.name,k.version,k.kind,k.digest,k.at,length(k.content) AS characters
          FROM workboard_knowledge_versions k WHERE k.project_id=? AND NOT EXISTS
          (SELECT 1 FROM workboard_knowledge_versions n WHERE n.project_id=k.project_id AND n.name=k.name AND n.version>k.version)
          ORDER BY k.name""",(project,))],"content_on_demand":True}
    if len(tail) not in (2,3) or tail[0]!="knowledge":
        raise BoardError(404,"Route not found")
    name=_alias(tail[1],"knowledge name")
    if method=="GET":
        version=_number(tail[2],"version",1,_MAX_KNOWLEDGE_VERSIONS) if len(tail)==3 else None
        row=c.execute("""SELECT name,version,kind,content,digest,at FROM workboard_knowledge_versions
           WHERE project_id=? AND name=? AND (? IS NULL OR version=?) ORDER BY version DESC LIMIT 1""",
           (project,name,version,version)).fetchone()
        if row is None:
            raise BoardError(404,"Knowledge pack not found")
        return {"pack":dict(row),"trust":"project_authored_untrusted_text"}
    if method!="POST" or len(tail)!=2:
        raise BoardError(404,"Route not found")
    board._permit(principal,"admin","owner")
    _strict(body,{"kind","content","expected_version"})
    kind=_enum(body.get("kind"),("architecture","standards","skill","context"),"knowledge type")
    content=_text(body.get("content"),"knowledge content",maximum=8000,required=True)
    if _SECRET_TEXT.search(content):
        raise BoardError(400,"Knowledge packs must not contain credentials or lease receipts")
    expected=_number(body.get("expected_version"),"expected_version",0,_MAX_KNOWLEDGE_VERSIONS)
    current=c.execute("SELECT COALESCE(max(version),0) FROM workboard_knowledge_versions WHERE project_id=? AND name=?",
                      (project,name)).fetchone()[0]
    if expected!=current:
        raise BoardError(409,"Knowledge pack version changed")
    if current>=_MAX_KNOWLEDGE_VERSIONS or (current==0 and c.execute(
       "SELECT count(DISTINCT name) FROM workboard_knowledge_versions WHERE project_id=?",(project,)).fetchone()[0]>=_MAX_KNOWLEDGE_NAMES):
        raise BoardError(429,"Knowledge pack capacity reached")
    digest=hashlib.sha256(content.encode("utf-8")).hexdigest()
    c.execute("INSERT INTO workboard_knowledge_versions VALUES(?,?,?,?,?,?,?)",
              (project,name,current+1,kind,content,digest,_iso(now)))
    board._event(c,project,None,"knowledge_versioned",principal,{"name":name,"version":current+1})
    return {"name":name,"version":current+1,"digest":digest}

def validate_metadata(c,tail,method,body,request_keys=()):
    receipts=stored_receipts(c)
    reject_visible_secrets(list(request_keys),receipts)
    if method in ("POST","PATCH"):
        # The exact lease proof is accepted only in the dedicated field for
        # fenced reports, never duplicated inside user-visible metadata.
        fenced=(len(tail)==2 and tail[0] in ("usage","evidence","execution") and method=="POST")
        visible={k:v for k,v in body.items() if not (fenced and k=="lease_id")}
        extra=(body.get("lease_id"),) if fenced and isinstance(body.get("lease_id"),str) else ()
        reject_visible_secrets([tail,visible],receipts+extra)
    return receipts

def dispatch(board,c,project,tail,method,query,body,principal,now):
    receipts=validate_metadata(c,tail,method,body)
    return public_value(_dispatch(board,c,project,tail,method,query,body,principal,now),receipts)

def _dispatch(board,c,project,tail,method,query,body,principal,now):
    if contains_oauth_secret(body):
        raise BoardError(400,"OAuth credentials belong only in the connector authorization flow")
    if query:
        raise BoardError(400,"Oversight endpoints do not accept query parameters")
    if method=="GET" and tail==["summary"]:
        return _health(board,c,project,principal,now)
    if method=="GET" and tail==["policy"]:
        return _policy_view(board,c,project,principal,now)
    if method=="PATCH" and len(tail) in (1,2) and tail[0]=="policy":
        board._permit(principal,"admin","owner")
        subject="*" if len(tail)==1 else tail[1]
        value=policy(body)
        if subject!="*":
            if _MEMBER.fullmatch(subject) and c.execute(
                 "SELECT 1 FROM sqlite_master WHERE type='table' AND name='auth_member_projects'").fetchone():
                valid=c.execute("""SELECT 1 FROM auth_members m LEFT JOIN auth_member_projects p
                    ON p.member_id=m.id AND p.project_id=? WHERE m.id=? AND m.revoked_at IS NULL
                    AND (m.admin=1 OR (p.revoked_at IS NULL AND p.role IN ('owner','agent')))""",(project,subject)).fetchone()
                if not valid:
                    raise BoardError(404,"Active scoped member not found")
            elif _CREDENTIAL.fullmatch(subject):
                a=c.execute("SELECT role,project,revoked_at FROM auth_tokens WHERE id=?",(subject,)).fetchone()
                if a is None or a["project"]!=project or a["role"] not in ("owner","agent"):
                    raise BoardError(404,"Scoped subject not found")
                mapped=subject_for_credential(c,project,subject)!=subject
                existing=c.execute("SELECT 1 FROM workboard_oversight_policies WHERE project_id=? AND subject_id=?",
                                   (project,subject)).fetchone() is not None
                if mapped:
                    # Only explicit clearing of an already-existing scoped
                    # inherited policy is allowed, even if its old token was
                    # revoked. Never silently replace it or create child caps.
                    if any(v is not None for v in value.values()) or not existing:
                        raise BoardError(409,"Choose the owning member; existing historical cap may only be cleared explicitly")
                elif a["revoked_at"] is not None:
                    raise BoardError(404,"Active scoped subject not found")
            else:
                raise BoardError(400,"Invalid credential or member subject")
        if any(v is not None for v in value.values()):
            c.execute("""INSERT INTO workboard_oversight_policies VALUES(?,?,?)
             ON CONFLICT(project_id,subject_id) DO UPDATE SET policy=excluded.policy""",(project,subject,_json(value)))
        else:
            c.execute("DELETE FROM workboard_oversight_policies WHERE project_id=? AND subject_id=?",(project,subject))
        board._event(c,project,None,"oversight_policy_changed",principal)
        return _policy_view(board,c,project,principal,now)
    if len(tail) in (2,3) and tail[0]=="capabilities":
        rid=board._runner_id(tail[1])
        row=c.execute("SELECT credential_id FROM workboard_runners WHERE project_id=? AND id=?",(project,rid)).fetchone()
        if row is None:
            raise BoardError(404,"Runner not found")
        if method=="PATCH" and len(tail)==2:
            board._permit(principal,"agent")
            if row["credential_id"]!=board._principal_id(principal):
                raise BoardError(403,"Runner is not your scoped credential")
            val=profile(body)
            digest=_hash(val)
            prior=c.execute("SELECT digest FROM workboard_capabilities WHERE project_id=? AND runner_id=?",(project,rid)).fetchone()
            if prior is None or prior["digest"]!=digest:
                c.execute("""INSERT INTO workboard_capabilities VALUES(?,?,?,?,NULL,?)
                    ON CONFLICT(project_id,runner_id) DO UPDATE SET profile=excluded.profile,digest=excluded.digest,
                    reviewed_digest=NULL,updated_at=excluded.updated_at""",(project,rid,_json(val),digest,_iso(now)))
                board._event(c,project,None,"capabilities_changed",principal,{"runner_id":rid})
        elif method=="PATCH" and len(tail)==3 and tail[2]=="review":
            board._permit(principal,"admin","owner")
            _strict(body,{"expected_digest","reviewed"})
            expected=body.get("expected_digest")
            if not isinstance(expected,str) or not re.fullmatch("[a-f0-9]{64}",expected):
                raise BoardError(400,"Expected capability profile digest")
            reviewed=_bool(body.get("reviewed"),"reviewed")
            result=c.execute("UPDATE workboard_capabilities SET reviewed_digest=? WHERE project_id=? AND runner_id=? AND digest=?",
                (expected if reviewed else None,project,rid,expected))
            if result.rowcount!=1:
                raise BoardError(409,"Capability profile changed or missing")
            board._event(c,project,None,"capabilities_review_changed",principal,{"runner_id":rid,"reviewed":reviewed})
        elif method!="GET" or len(tail)!=2:
            raise BoardError(404,"Route not found")
        return {"runner_id":rid,"capabilities":context(c,project,principal,now)["caps"].get(rid)}
    if len(tail)==2 and tail[0]=="requirements":
        task=_id(tail[1])
        row=board._task(c,project,task)
        if method=="PATCH":
            set_requirements(board,c,project,task,body,principal,now)
        elif method!="GET":
            raise BoardError(404,"Route not found")
        ctx=board._route_context(c,project,principal,now)
        route=board._effective_route(ctx,task)
        # Recommendations are advisory, only for the existing route policy,
        # and are never authority to access another machine.
        candidates=recommended(ctx,task,route)
        return {"task_id":task,"requirements":ctx["oversight"]["requirements"].get(task,requirements({})),
                "candidates":candidates,"model_advice":model_advice(c,project,task,ctx,candidates,row)}
    if len(tail)==2 and tail[0]=="execution" and method=="POST":
        from .mission import report
        return report(board,c,project,_id(tail[1]),body,principal,now)
    if len(tail)==2 and tail[0]=="usage" and method=="POST":
        return _report_usage(board,c,project,_id(tail[1]),body,principal,now)
    if len(tail)==2 and tail[0]=="evidence":
        task=_id(tail[1])
        board._task(c,project,task)
        if method=="GET":
            return {"evidence":[{"id":r["evidence_id"],"record":json.loads(r["record"]),"at":r["at"],
                                 "source":"self_reported"}
                                for r in c.execute("SELECT evidence_id,record,at FROM workboard_structured_evidence WHERE project_id=? AND task_id=? ORDER BY at,evidence_id",(project,task))]}
        if method=="POST":
            board._permit(principal,"admin","owner","agent")
            _strict(body,{"evidence_id","lease_id","runner_id","record"})
            return _insert_fenced(board,c,project,task,body,principal,now,"evidence",
                    _record_id(body.get("evidence_id")),_evidence_record(body.get("record")))
    if tail and tail[0]=="git":
        from . import github_events
        return github_events.board_api(board,c,project,tail[1:],method,body,principal,now)
    if tail and tail[0]=="knowledge":
        return _knowledge(c,project,tail,method,body,board,principal,now)
    raise BoardError(404,"Route not found")
