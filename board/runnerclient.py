"""Local opt-in runner identity and bounded readiness heartbeat.

A runner is a scoped credential's local execution context, not a remote agent
launcher. Board receives an opaque ID, friendly label and bounded readiness
enums only. Model/provider/profile/checkout configuration stays local.
"""
from __future__ import annotations

import ipaddress
import json
import os
import sys
import re
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

from . import t3bridge
from .secret_guard import OAUTH_SECRET

RunnerError = t3bridge.BridgeError
RUNNER = re.compile(r"runner_[0-9a-f]{32}\Z")
KINDS = {"cli", "t3"}


def agent_profile(c):
    value, _ = c.request("GET", "/me")
    if not isinstance(value, dict) or value.get("role") != "agent" or value.get("project") != c.project:
        raise RunnerError("Runner registration requires a dedicated project-scoped Agent token.", exit_code=5)
    t3bridge.safe_id(value.get("id"))
    return value


def agent_identity(c):
    return agent_profile(c)["id"]


def local_state(path):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 8192:
            raise ValueError
        if os.name != "nt" and path.stat().st_mode & 0o077:
            raise ValueError
        import json
        s = json.loads(path.read_text(encoding="utf-8"))
        allowed = {"schema", "kind", "label", "board", "principal_id", "config", "participate",
                   "configured", "runner_id", "sharing_generation", "sharing_allowed", "sharing_intent"}
        if (not isinstance(s, dict) or set(s) - allowed or s.get("schema") != 1
                or s.get("kind") not in KINDS or type(s.get("participate")) is not bool
                or type(s.get("configured")) is not bool
                or not t3bridge.DIGEST.fullmatch(s.get("board", ""))
                or not t3bridge.DIGEST.fullmatch(s.get("config", ""))):
            raise ValueError
        safe_label(s.get("label"))
        t3bridge.safe_id(s.get("principal_id"))
        if "runner_id" in s and not RUNNER.fullmatch(s["runner_id"]):
            raise ValueError
        if ("sharing_generation" in s) != ("sharing_allowed" in s):
            raise ValueError
        if "sharing_generation" in s and (type(s["sharing_generation"]) is not int
                or not 0 <= s["sharing_generation"] <= 1000000000
                or type(s["sharing_allowed"]) is not bool):
            raise ValueError
        if "sharing_intent" in s and (not isinstance(s["sharing_intent"], str)
                or not re.fullmatch(r"[a-f0-9]{32}", s["sharing_intent"])
                or s.get("sharing_allowed") is not False):
            raise ValueError
        return s
    except (OSError, ValueError, TypeError, RunnerError):
        raise RunnerError("Local runner state is missing, invalid or not private.", exit_code=4) from None


def safe_label(value):
    # Friendly owner-chosen label, not automatic host/path/IP enumeration.
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}", value):
        raise RunnerError("Runner label must be 1..64 letters, numbers, spaces, dots, dashes or underscores.", exit_code=2)
    if OAUTH_SECRET.search(value) or re.match(r"(?i)^(?:awb|aws|awp|awo|awc|awq|tok)_[A-Za-z0-9_-]+$", value):
        raise RunnerError("Use a friendly label, not a credential.", exit_code=2)
    try:
        ipaddress.ip_address(value)
    except ValueError:
        pass
    else:
        raise RunnerError("Use a friendly label, not an IP address.", exit_code=2)
    return value


def board_digest(c):
    return t3bridge.digest({"board": c.base, "project": c.project})


def local_config(kind, args, *, configured=None):
    if kind == "cli":
        if any(getattr(args, field, None) for field in ("t3", "base_dir", "workflow", "configured")):
            raise RunnerError("CLI runners do not use T3 profile or workflow settings.", exit_code=2)
        return {"kind": "cli", "configured": True}
    exe = getattr(args, "t3", None)
    base = getattr(args, "base_dir", None)
    workflow = getattr(args, "workflow", None)
    approved = bool(getattr(args, "configured", False)) if configured is None else configured
    # Paths remain only in this process, hashed into local state.
    if exe:
        raw = Path(exe).expanduser()
        if not raw.is_absolute():
            raise RunnerError("T3 executable must be an absolute local path.", exit_code=2)
        exe = str(raw.resolve())
    if base:
        raw = Path(base).expanduser()
        if not raw.is_absolute():
            raise RunnerError("T3 base directory must be an absolute local path.", exit_code=2)
        base = str(raw.resolve())
    if workflow:
        workflow = t3bridge.safe_id(workflow)
    if approved and not (exe and base and workflow):
        raise RunnerError("Explicit workflow configuration requires --t3, --base-dir and --workflow.", exit_code=2)
    return {"kind": "t3", "t3": exe, "base_dir": base, "workflow": workflow, "configured": approved}


def probe(config, participate):
    """Report only local self-observation; no provider/model/workflow starts."""
    if config["kind"] == "cli":
        ready = bool(participate)
        return {"ready": ready, "reason": "ready" if ready else "local_disabled"}, {
            "kind": "cli", "participating": bool(participate), "configured": True}
    installed = server_online = False
    version = None
    exe = config.get("t3")
    base = config.get("base_dir")
    workflow = config.get("workflow")
    configured = config["configured"]
    reason = "not_installed"
    if exe:
        path = Path(exe)
        installed = path.is_file() and path.suffix.lower() not in {".cmd", ".bat", ".ps1", ".vbs", ".js"}
    if installed:
        reason = "workflow_unavailable"
    if installed and base and participate:
        try:
            t3 = t3bridge.T3(SimpleNamespace(t3=exe, base_dir=base, workflow=workflow or "visibility-probe"))
            version = t3.version()
            reason = "t3_unreachable"
            if not isinstance(t3.list(), list):
                raise RunnerError("Unexpected local T3 list response.", exit_code=3)
            server_online = True
            reason = "workflow_unavailable" if not configured else "ready"
        except RunnerError as exc:
            # Distinguish invalid local profile vs an unreachable running server,
            # without copying command output, paths, or provider details.
            reason = "configuration_invalid" if exc.exit_code == 2 else "t3_unreachable"
    ready = bool(participate and installed and server_online and configured)
    report = {"ready": ready, "reason": "ready" if ready else "local_disabled" if not participate else reason if reason != "ready" else "unknown"}
    detail = {"kind": "t3", "participating": bool(participate), "installed": installed,
              "installed_verified": bool(version), "server_online": server_online, "workflow_configured": configured,
              "configuration_self_reported": True}
    if version:
        detail["version"] = version
    return report, detail


class LocalRunner:
    def __init__(self, c, path):
        self.c = c
        self.path = t3bridge.state_path(path)
        self.s = None
        self.base = c.project_path("/runners")

    def load(self, *, verify=True):
        self.s = local_state(self.path)
        if self.s["board"] != board_digest(self.c):
            raise RunnerError("Runner state belongs to another board or project.", exit_code=4)
        if verify and self.s["principal_id"] != agent_identity(self.c):
            raise RunnerError("Runner state belongs to another scoped Agent credential.", exit_code=5)
        return self.s

    def save(self):
        t3bridge.write_state(self.path, self.s)

    def verify_config(self, args, *, t3_dispatch=False):
        config = local_config(self.s["kind"], args, configured=True if t3_dispatch else None)
        if t3bridge.digest(config) != self.s["config"]:
            raise RunnerError("Runner local configuration differs; re-use the approved settings or register a new dedicated runner.", exit_code=4)
        if t3_dispatch and (self.s["kind"] != "t3" or not self.s["configured"]):
            raise RunnerError("T3 dispatch requires the opted-in, locally configured T3 runner.", exit_code=4)
        return config

    @property
    def id(self):
        if not self.s or not RUNNER.fullmatch(self.s.get("runner_id", "")):
            raise RunnerError("Runner registration is incomplete; retry the same register command.", exit_code=4)
        return self.s["runner_id"]

    def req(self, method, suffix, body=None):
        value, _ = self.c.request(method, self.base + suffix, body,
                                    idempotent=False)
        if not isinstance(value, dict):
            raise RunnerError("Unexpected runner response.", exit_code=4)
        return value

    def status(self):
        return self.req("GET", "/" + self.id)

    def validate_status(self, data, *, require_ready=False):
        runner = data.get("runner") if isinstance(data, dict) else None
        if not isinstance(runner, dict) or runner.get("id") != self.id or runner.get("owned") is not True or runner.get("kind") != self.s["kind"]:
            raise RunnerError("Runner identity is not confirmed.", exit_code=5)
        if require_ready and not (self.s["participate"] and runner.get("enabled") is True
                                 and runner.get("online") is True and runner.get("reported_ready") is True):
            raise RunnerError("Runner is locally disabled, awaiting owner approval, stale, or not ready. No dispatch.", exit_code=4)
        sharing = runner.get("sharing")
        if require_ready and isinstance(sharing, dict) and sharing.get("consented") is True:
            if self.s.get("sharing_generation") != sharing.get("generation") or self.s.get("sharing_allowed") is not True:
                raise RunnerError("Shared use is not acknowledged in this local state. Review the current policy and consent or deny before new work.", exit_code=4)
        return data

    def heartbeat(self, report):
        data = self.req("POST", "/" + self.id + "/heartbeat", report)
        return self.validate_status(data)

    def gate(self, *, kind=None, args=None, refresh=False):
        # Re-read atomic local consent, not cached state, before new admission.
        # An existing exact lease may finish normally after admission pause.
        self.load()
        if kind is not None and self.s["kind"] != kind:
            raise RunnerError("Runner type does not match this local dispatch.", exit_code=4)
        if not self.s["participate"]:
            raise RunnerError("Local runner participation is disabled.", exit_code=4)
        if kind == "t3":
            config = self.verify_config(args, t3_dispatch=True)
            data = self.validate_status(self.status(), require_ready=True)
            if refresh:
                report, _ = probe(config, True)
                self.load(verify=False)
                if not self.s["participate"]:
                    raise RunnerError("Local runner participation was disabled during readiness probe.", exit_code=4)
                data = self.validate_status(self.heartbeat(report), require_ready=True)
                self.load(verify=False)
                if not self.s["participate"]:
                    try:
                        self.heartbeat({"ready": False, "reason": "local_disabled"})
                    finally:
                        raise RunnerError("Local runner participation was disabled.", exit_code=4)
        else:
            data = self.validate_status(self.status(), require_ready=True)
        return data

    def register(self, args):
        profile = agent_profile(self.c)
        identity = profile["id"]
        kind, label = args.kind, args.label
        if profile.get("credential_kind") == "human":
            raise RunnerError("Human member credentials cannot register machines; redeem a paired child credential.", exit_code=5)
        if profile.get("credential_kind") == "runner":
            paired_kind, paired_label = profile.get("machine_kind"), profile.get("machine_label")
            if kind not in {None, paired_kind} or label not in {None, paired_label}:
                raise RunnerError("Runner label/kind must match the one-time pairing.", exit_code=5)
            kind, label = paired_kind, paired_label
        elif kind is None or label is None:
            raise RunnerError("Legacy Agent credentials require explicit --kind and --label.", exit_code=2)
        label = safe_label(label)
        if self.c.token and self.c.token in label:
            raise RunnerError("Use a friendly label, not the current credential.", exit_code=2)
        config = local_config(kind, args)
        # Bind label/config before server mutation; repeating the exact local
        # state can recover a lost register response without creating a runner.
        with t3bridge.lock_state(self.path):
            if self.path.exists():
                self.load()
                if (self.s["kind"] != kind or self.s["label"] != label
                        or self.s["config"] != t3bridge.digest(config)):
                    raise RunnerError("Saved runner registration has a different identity/configuration.", exit_code=4)
                if self.s["participate"] != bool(args.participate):
                    raise RunnerError("Use runner enable/disable to change local participation.", exit_code=4)
            else:
                routing, _ = self.c.request("GET", self.c.project_path("/routing"))
                if not isinstance(routing, dict) or not isinstance(routing.get("runners"), list):
                    raise RunnerError("Board runner routing is unavailable.", exit_code=4)
                if any(isinstance(r, dict) and r.get("owned") is True for r in routing["runners"]):
                    raise RunnerError("This credential already has a runner; recover its state or use a distinct Agent token.", exit_code=4)
                self.s = {"schema": 1, "kind": kind, "label": label, "board": board_digest(self.c),
                          "principal_id": identity, "config": t3bridge.digest(config),
                          "configured": config["configured"], "participate": bool(args.participate)}
                self.save()
            report, detail = probe(config, self.s["participate"])
            data = self.req("POST", "/register", {"label": label, "kind": kind, **report})
            runner = data.get("runner")
            rid = runner.get("id") if isinstance(runner, dict) else None
            if (not isinstance(rid, str) or not RUNNER.fullmatch(rid)
                    or runner.get("owned") is not True or runner.get("kind") != kind or self.s.get("runner_id") not in {None, rid}):
                raise RunnerError("Registration receipt is not confirmed; retry the same state.", exit_code=4)
            self.s["runner_id"] = rid
            self.save()
            return {**self.validate_status(data), "local": detail}

    def pulse(self, args):
        # Probe outside the state lock: a slow native T3 check must never
        # prevent the operator from persisting local opt-out immediately.
        self.load()
        config = self.verify_config(args)
        report, detail = probe(config, self.s["participate"])
        self.load(verify=False)
        self.verify_config(args)
        if not self.s["participate"]:
            report = {"ready": False, "reason": "local_disabled"}
            detail["participating"] = False
        try:
            data = self.heartbeat(report)
        except Exception:
            # Even a lost ready pulse cannot authorise local dispatch after
            # opt-out; make a best-effort compensating false pulse.
            self.load(verify=False)
            if not self.s["participate"] and report["ready"]:
                try:
                    self.heartbeat({"ready": False, "reason": "local_disabled"})
                except Exception:
                    pass
            raise
        self.load(verify=False)
        if report["ready"] and not self.s["participate"]:
            data = self.heartbeat({"ready": False, "reason": "local_disabled"})
            detail["participating"] = False
        return {**data, "local": detail}

    def sharing_consent(self, args):
        generation = t3bridge.bounded(args.generation, 0, 1000000000, "Sharing generation")
        allow = args.allow is True
        if not allow:
            # Local denial applies before the network round trip; a missed
            # server reply cannot silently re-authorize shared admission.
            with t3bridge.lock_state(self.path):
                self.load(verify=False)
                self.s["sharing_generation"] = generation
                self.s["sharing_allowed"] = False
                self.s.pop("sharing_intent", None)
                self.save()
        self.load()
        data = self.validate_status(self.status())
        share = data["runner"].get("sharing")
        if not isinstance(share, dict) or share.get("can_ack") is not True:
            raise RunnerError("Only the exact paired local runner may acknowledge sharing.", exit_code=5)
        if share.get("generation") != generation:
            raise RunnerError("Sharing policy changed; run runner status and review the current generation.", exit_code=4)
        if allow:
            if share.get("mode") not in {"project", "members"} or share.get("member_ids_visible") is not True or not isinstance(share.get("member_ids"), list):
                raise RunnerError("Private or invalid sharing policy cannot be approved.", exit_code=4)
            if not sys.stdin.isatty():
                raise RunnerError("Allowing shared machine use requires an interactive local terminal confirmation.", exit_code=2)
            policy = {k: share[k] for k in ("mode", "member_ids", "include_unattributed", "generation")}
            print("Review this exact machine sharing policy:", file=sys.stderr)
            print(json.dumps(policy, ensure_ascii=True, indent=2), file=sys.stderr)
            print("Type ALLOW to consent to this policy on this local machine:", file=sys.stderr, flush=True)
            if sys.stdin.readline(64).strip() != "ALLOW":
                raise RunnerError("Sharing consent not granted.", exit_code=2)
            intent = uuid.uuid4().hex
            with t3bridge.lock_state(self.path):
                self.load(verify=False)
                self.s["sharing_generation"] = generation
                self.s["sharing_allowed"] = False
                self.s["sharing_intent"] = intent
                self.save()
        receipt = self.validate_status(self.req("POST", "/" + self.id + "/sharing-consent",
                                                {"generation": generation, "allow": allow}))
        result = receipt["runner"].get("sharing")
        if not isinstance(result, dict) or result.get("generation") != generation or result.get("consented") is not allow:
            raise RunnerError("Sharing consent outcome uncertain; inspect runner status.", exit_code=4)
        if allow:
            superseded = False
            with t3bridge.lock_state(self.path):
                self.load(verify=False)
                if self.s.get("sharing_intent") != intent:
                    superseded = True
                else:
                    self.s["sharing_generation"] = generation
                    self.s["sharing_allowed"] = True
                    self.s.pop("sharing_intent", None)
                    self.save()
            if superseded:
                try:
                    self.req("POST", "/" + self.id + "/sharing-consent", {"generation": generation, "allow": False})
                finally:
                    raise RunnerError("Local sharing decision was superseded; inspect current status.", exit_code=4)
        return {**receipt, "local": {"sharing_generation": generation, "sharing_allowed": allow}}

    def action(self, args):
        action = args.runner_action
        if action == "sharing-consent":
            return self.sharing_consent(args)
        if action == "register":
            return self.register(args)
        if action == "status":
            self.load()
            return {**self.validate_status(self.status()), "local": {
                "kind": self.s["kind"], "participating": self.s["participate"],
                "configured": self.s["configured"], "sharing_generation": self.s.get("sharing_generation"),
                "sharing_allowed": self.s.get("sharing_allowed", False)}}
        if action == "disable":
            # Persist local off before attempting any network mutation.
            with t3bridge.lock_state(self.path):
                self.load(verify=False)
                self.s["participate"] = False
                self.save()
            # Network/auth failure cannot undo the local opt-out.
            if self.s["principal_id"] != agent_identity(self.c):
                raise RunnerError("Local participation disabled; credential mismatch, no remote mutation.", exit_code=5)
            return {**self.heartbeat({"ready": False, "reason": "local_disabled"}),
                    "local": {"kind": self.s["kind"], "participating": False}}
        if action == "enable":
            self.load()
            with t3bridge.lock_state(self.path):
                self.load(verify=False)
                self.verify_config(args)
                self.s["participate"] = True
                self.save()
            return self.pulse(args)
        if action in {"heartbeat", "watch"}:
            interval = t3bridge.bounded(args.interval, 1, 30, "Heartbeat interval") if action == "watch" else 1
            max_seconds = t3bridge.bounded(args.max_seconds, 1, 7200, "Watch seconds") if action == "watch" else 1
            deadline = time.monotonic() + max_seconds
            heartbeats = 0
            while heartbeats == 0 or time.monotonic() < deadline:
                data = self.pulse(args)
                heartbeats += 1
                if action == "heartbeat" or not self.s["participate"] or time.monotonic() >= deadline:
                    break
                time.sleep(min(interval, max(0, deadline - time.monotonic())))
            return {**data, "heartbeats": heartbeats}
        raise RunnerError("Unknown local runner action.", exit_code=2)


def for_dispatch(c, state, *, kind=None, args=None, refresh=False):
    runner = LocalRunner(c, state)
    runner.gate(kind=kind, args=args, refresh=refresh)
    return runner


def execute(args, c):
    if args.request_id:
        raise RunnerError("Runner registration/heartbeat owns its idempotent scope; do not supply --request-id.", exit_code=2)
    try:
        return LocalRunner(c, args.state).action(args)
    except OSError:
        raise RunnerError("Local runner state could not be accessed.", exit_code=3) from None
