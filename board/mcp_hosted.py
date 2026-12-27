"""Opt-in hosted MCP/OAuth integration on Workboard's trusted same-origin server."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from html import escape
from urllib.parse import parse_qs, urlsplit

from . import mcp
from .auth import Auth, AuthError
from .domain import BoardError
from .mcp_http import HttpServer, accepted, decoded_name
from .oauth_grants import GrantStore, Client, Principal, OAuthError, READ, WRITE, CONVERSATION_READ, CONVERSATION_WRITE


def startup(server, address, db):
    if os.getenv("BOARD_MCP_HOSTED") != "on":
        return None
    origin = os.environ.get("BOARD_MCP_PUBLIC_ORIGIN", "")
    if (address[0] != "127.0.0.1" or not origin.startswith("https://")
            or urlsplit(origin).path or os.environ.get("BOARD_BROWSER_ORIGIN") != origin):
        raise ValueError("Hosted MCP requires exact HTTPS BOARD_BROWSER_ORIGIN and loopback backend")
    from .http import browser_origin_parts
    browser_origin_parts(origin)
    prefix=os.environ.get("BOARD_MCP_PUBLIC_PREFIX","")
    if prefix and not re.fullmatch(r"(?:/[A-Za-z0-9][A-Za-z0-9_-]{0,62}){1,4}",prefix):
        raise ValueError("Invalid trusted hosted public prefix")
    home=os.environ.get("BOARD_MCP_BOARD_HOME_PATH",prefix+"/")
    if not re.fullmatch(r"/(?:[A-Za-z0-9][A-Za-z0-9_-]{0,99}/)*",home):
        raise ValueError("Invalid trusted board home path")
    only_project=os.environ.get("BOARD_MCP_PROJECT")
    if only_project:
        import boardctl
        boardctl.identifier(only_project,"project")
    raw = json.loads(os.environ["BOARD_MCP_CLIENTS_JSON"])
    if not isinstance(raw, list) or not 1 <= len(raw) <= 16:
        raise ValueError("One to sixteen preregistered clients required")
    clients = []
    for row in raw:
        if not isinstance(row, dict) or set(row) != {"client_id","redirect_uri","label","scopes"} or not isinstance(row["scopes"], list):
            raise ValueError("Invalid hosted client configuration")
        clients.append(Client(row["client_id"], row["redirect_uri"], row["label"], frozenset(row["scopes"])))
    return Hosted(server, db, origin, clients, prefix=prefix, home=home, only_project=only_project)


class Hosted:
    def __init__(self, server, db, origin, clients, *, prefix="",home="/",only_project=None):
        self.server = server
        self.origin = origin
        self.prefix=prefix
        self.home=home
        self.only_project=only_project or None
        self.public_base=origin+prefix
        self.resource = self.public_base + "/api/v1/mcp"
        self.resource_metadata_path="/.well-known/oauth-protected-resource"+prefix+"/api/v1/mcp"
        self.issuer_metadata_path="/.well-known/oauth-authorization-server"+prefix
        self.metadata_url = origin + self.resource_metadata_path
        self.store = GrantStore(db, issuer=self.public_base, resource=self.resource, clients=clients,
                                authorize=self.allowed)
        self.sessions = {}
        self.lock = threading.Lock()
        self.attempts = []
        self.slots = threading.BoundedSemaphore(8)
        self.prune = HttpServer.prune.__get__(self)
        self.start_session = HttpServer.start_session.__get__(self)
        self.session = HttpServer.session.__get__(self)

    def principal(self, p):
        if self.only_project and p.project!=self.only_project:
            raise AuthError(403,"Connector is restricted to its configured project")
        with self.server.auth.connect() as conn:
            row = conn.execute("SELECT * FROM auth_tokens WHERE id=?", (p.credential_id,)).fetchone()
            fresh = Auth.principal_for_row(conn, row, allow_runner=False)
        if (fresh.get("credential_kind") != "human" or fresh.get("member_id") != p.member_id
                or fresh.get("project") != p.project or fresh.get("role") not in {"viewer","agent","owner"}):
            raise AuthError(403, "Scoped human member required")
        return fresh

    def allowed(self, p, scopes):
        try:
            principal = self.principal(p)
            return WRITE not in scopes or principal["role"] in {"agent","owner"}
        except AuthError:
            return False

    def metadata(self):
        return {**self.store.metadata(),
                "authorization_endpoint": self.public_base + "/api/v1/oauth/authorize",
                "token_endpoint": self.public_base + "/api/v1/oauth/token",
                "revocation_endpoint": self.public_base + "/api/v1/oauth/revoke"}

    def throttle(self):
        now = time.monotonic()
        self.attempts[:] = [t for t in self.attempts if now-t < 60]
        if len(self.attempts) >= 180:
            raise AuthError(429, "OAuth request capacity reached")
        self.attempts.append(now)

    def boundary(self, h):
        expected = urlsplit(self.origin).netloc
        for key in ("Host","Origin","Authorization","Content-Type","Content-Length","Cookie","Mcp-Method",
                    "Mcp-Name","Mcp-Session-Id","MCP-Protocol-Version","Accept","Expect",
                    "Transfer-Encoding","Content-Encoding"):
            if len(h.headers.get_all(key, [])) > 1:
                raise AuthError(400,"Ambiguous request headers")
        if h.headers.get("Host") != expected:
            raise AuthError(403,"Unexpected hosted authority")
        if h.headers.get("Origin") not in (None,self.origin):
            raise AuthError(403,"Cross-origin requests are disabled")
        if any(k in h.headers for k in ("Transfer-Encoding","Content-Encoding","Expect")):
            raise AuthError(400,"Unsupported request framing")
        if h.command in {"GET","HEAD"} and h.headers.get("Content-Length","0") != "0":
            raise AuthError(400,"Unexpected body")

    def human(self,h):
        if h.authorization_header() is not None:
            raise AuthError(403,"Browser member session required")
        actual, session = h.principal()
        if session is None or actual.get("credential_kind") != "human" or actual.get("role") not in {"viewer","agent","owner"}:
            raise AuthError(403,"Sign in with a project-scoped human member credential")
        p = Principal(actual["member_id"],actual["id"],actual["project"])
        self.principal(p)
        binding = base64.urlsafe_b64encode(hashlib.sha256(h.session_cookie().encode("ascii")).digest()).rstrip(b"=").decode()
        return p, binding

    def response(self,h,status,data=None,headers=None,content_type="application/json; charset=utf-8"):
        payload = (mcp.compact_json(data).encode("utf-8") if isinstance(data,dict)
                   else data if isinstance(data,bytes) else b"")
        h.send_response(status)
        h.headers_common(content_type,len(payload))
        h.send_header("Pragma","no-cache")
        for key,value in (headers or {}).items():
            h.send_header(key,value)
        h.end_headers()
        if h.command != "HEAD" and payload:
            h.wfile.write(payload)

    def form(self,h):
        if h.headers.get_content_type() != "application/x-www-form-urlencoded":
            raise AuthError(415,"Form-urlencoded body required")
        raw = self.read(h,16384)
        try:
            parsed = parse_qs(raw.decode("utf-8"),strict_parsing=True,keep_blank_values=True,
                              errors="strict",max_num_fields=16)
            if any(len(v)!=1 for v in parsed.values()):
                raise ValueError()
        except (ValueError,UnicodeError):
            raise AuthError(400,"Invalid OAuth form") from None
        return {k:v[0] for k,v in parsed.items()}

    def read(self,h,maximum):
        length=h.headers.get("Content-Length","")
        if not re.fullmatch(r"[0-9]{1,9}",length):
            raise AuthError(411,"Content-Length required")
        n=int(length)
        if not 0<n<=maximum:
            raise AuthError(413,"Request too large")
        raw=h.rfile.read(n)
        if len(raw)!=n:
            raise AuthError(400,"Short body")
        return raw

    def json_body(self,h):
        if h.headers.get_content_type()!="application/json":
            raise AuthError(415,"JSON required")
        try:
            return json.loads(self.read(h,mcp.MAX_LINE).decode("utf-8"),
                              object_pairs_hook=mcp.unique_object,parse_constant=mcp.reject_constant)
        except (ValueError,UnicodeError,RecursionError):
            raise AuthError(400,"Invalid JSON") from None

    def handle(self,h,parts,query):
        if not self.slots.acquire(blocking=False):
            return self.response(h,503,{"error":"connector_capacity"},{"Retry-After":"1"})
        def abort():
            try:
                import socket
                h.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        timer=threading.Timer(45,abort)
        timer.daemon=True
        timer.start()
        try:
            try:
                return self.handle_bounded(h,parts,query)
            except AuthError as e:
                return self.response(h,e.status,{"error":str(e)})
        except OSError:
            # Disconnected/timed-out peer; never emit a traceback/request.
            return
        finally:
            timer.cancel()
            self.slots.release()

    def handle_bounded(self,h,parts,query):
        self.boundary(h)
        target=urlsplit(h.path)
        if target.path != "/" + "/".join(parts):
            raise AuthError(404,"Noncanonical hosted endpoint")
        if target.query and parts != ["api","v1","oauth","authorize"]:
            raise AuthError(400,"Unexpected query parameters")
        # Never hold the board-wide update gate while an unauthenticated
        # network peer is still sending its request body.
        body=None
        if h.command=="POST":
            if parts in (["api","v1","oauth","token"],["api","v1","oauth","revoke"]):
                body=self.form(h)
            elif parts in (["api","v1","mcp"],["api","v1","oauth","begin"],
                            ["api","v1","oauth","consent"],["api","v1","oauth","revoke-grant"]):
                body=self.json_body(h)
        with self.server.update.lock:
            self.server.update.assert_admission(h.command,parts[2:] if parts[:2]==["api","v1"] else parts)
            if target.path==self.resource_metadata_path and h.command=="GET" and not query:
                return self.response(h,200,self.store.protected_resource())
            if target.path==self.issuer_metadata_path and h.command=="GET" and not query:
                return self.response(h,200,self.metadata())
            if parts==["api","v1","mcp"]:
                if query:
                    raise AuthError(400,"MCP does not accept query credentials or arguments")
                return self.rpc(h,body)
            if parts[:4]==["api","v1","oauth","assets"] and len(parts)==5:
                assets={"oauth.js":"text/javascript; charset=utf-8","styles.css":"text/css; charset=utf-8"}
                if h.command not in ("GET","HEAD") or parts[4] not in assets:
                    raise AuthError(404,"Unknown connector asset")
                return self.response(h,200,(self.server.web_dir/parts[4]).read_bytes(),content_type=assets[parts[4]])
            if parts[:3]!=["api","v1","oauth"] or len(parts)!=4:
                raise AuthError(404,"Route not found")
            action=parts[3]
            if action in ("authorize","connections") and h.command=="GET":
                if action=="authorize":
                    try:
                        if any(len(values)!=1 for values in query.values()):
                            raise OAuthError("invalid_request")
                        self.store.validate_request({k:v[0] for k,v in query.items()})
                    except OAuthError as e:
                        return self.response(h,400,{"error":e.code})
                # The landing page obtains the existing Strict cookie from a
                # same-origin fetch; never auto-consents on cross-site GET.
                # All query fields are revalidated on authenticated begin.
                html=(self.server.web_dir/"oauth.html").read_text(encoding="utf-8").replace("__BOARD_PREFIX__",escape(self.prefix,quote=True)).replace("__BOARD_HOME__",escape(self.home,quote=True))
                return self.response(h,200,html.encode("utf-8"),
                                     content_type="text/html; charset=utf-8")
            if query:
                raise AuthError(400,"OAuth endpoints do not accept query arguments")
            if action=="grants" and h.command=="GET":
                p,_=self.human(h)
                return self.response(h,200,{"grants":self.store.list_member(p)})
            if h.command!="POST":
                raise AuthError(405,"Method not allowed")
            if action in ("begin","consent","token") and self.server.update.claims_paused():
                raise AuthError(503,"Update queued; new OAuth grants paused")
            self.throttle()
            try:
                if action in ("token","revoke"):
                    if h.authorization_header() is not None or h.session_cookie() is not None or "Cookie" in h.headers:
                        raise AuthError(403,"Public OAuth client must not send browser credentials")
                    if action=="token":
                        return self.response(h,200,self.store.exchange(body))
                    if set(body) not in ({"client_id","token"},{"client_id","token","token_type_hint"}):
                        raise OAuthError("invalid_request")
                    self.store.revoke_token(body["token"],client_id=body["client_id"])
                    return self.response(h,200,{})
                p,binding=self.human(h)
                if not isinstance(body,dict):
                    raise OAuthError("invalid_request")
                if action=="begin":
                    return self.response(h,200,self.store.begin(body,principal=p,browser_session_binding=binding))
                if action=="consent" and set(body)=={"consent_id","approve"}:
                    url=self.store.consent(body["consent_id"],principal=p,browser_session_binding=binding,approve=body["approve"])
                    return self.response(h,200,{"redirect":url})
                if action=="revoke-grant" and set(body)=={"grant_id"}:
                    self.store.revoke_member(body["grant_id"],principal=p)
                    return self.response(h,200,{"ok":True})
                raise OAuthError("invalid_request")
            except OAuthError as e:
                return self.response(h,400,{"error":e.code})

    def challenge(self,h,scope=READ,error=None):
        value=f'Bearer resource_metadata="{self.metadata_url}", scope="{scope}"'
        if error:
            value+=f', error="{error}"'
        return self.response(h,401 if error!="insufficient_scope" else 403,{"error":error or "authorization_required"},
                             {"WWW-Authenticate":value})

    def rpc(self,h,msg):
        header=h.authorization_header() or ""
        token=header[7:] if header[:7].lower()=="bearer " else ""
        if "Cookie" in h.headers:
            raise AuthError(403,"MCP does not use browser cookies")
        try:
            grant=self.store.introspect(token,resource=self.resource)
            actual=self.principal(grant["principal"])
        except (OAuthError,AuthError):
            return self.challenge(h,error="invalid_token" if header else None)
        version=h.headers.get("MCP-Protocol-Version")
        sid=h.headers.get("Mcp-Session-Id")
        if h.command=="DELETE":
            if version not in mcp.LEGACY or self.session(sid,token,delete=True) is None:
                return self.response(h,404,{"error":"session_not_found"})
            return self.response(h,204)
        if h.command!="POST":
            return self.response(h,405,{"error":"method_not_allowed"},{"Allow":"POST, DELETE"})
        if not all(accepted(h.headers.get("Accept",""),t) for t in ("application/json","text/event-stream")):
            raise AuthError(406,"Invalid MCP Accept header")
        if not isinstance(msg,dict) or msg.get("jsonrpc")!="2.0" or not isinstance(msg.get("method"),str):
            return self.response(h,400,mcp.Server.error(None,-32600,"Invalid request"))
        ident=msg.get("id")
        if "id" in msg and (type(ident) not in (int,str) or isinstance(ident,str) and (len(ident)>120 or mcp.CREDENTIAL.search(ident))):
            return self.response(h,400,mcp.Server.error(None,-32600,"Invalid request ID"))
        method=msg["method"]
        params=msg.get("params",{})
        meta=params.get("_meta",{}) if isinstance(params,dict) else {}
        requested=meta.get("io.modelcontextprotocol/protocolVersion") if isinstance(meta,dict) else None
        bridge=HostedBridge(h,actual,grant,token)
        dispatcher=mcp.Server(bridge)
        def err(status,code,text,data=None):
            return self.response(h,status,mcp.Server.error(ident,code,text,data))
        if method=="initialize":
            if sid or requested is not None or version not in (None,*mcp.LEGACY):
                return err(400,-32600,"Invalid initialize")
            result=dispatcher.dispatch(msg)
            if not result or "result" not in result:
                return self.response(h,400,result)
            sid=self.start_session(token,dispatcher.legacy_version)
            if not sid:
                return err(503,-32603,"Session capacity reached")
            return self.response(h,200,result,{"Mcp-Session-Id":sid})
        if requested is not None or version==mcp.MODERN or method=="server/discover":
            if sid or not isinstance(requested,str) or version!=requested or h.headers.get("Mcp-Method")!=method:
                return err(400,-32020,"Header mismatch")
            if version!=mcp.MODERN:
                return err(400,-32022,"Unsupported protocol version",{"supported":mcp.SUPPORTED})
            names={"tools/call":"name","resources/read":"uri","prompts/get":"name"}
            if method in names:
                try:
                    name=decoded_name(h.headers.get("Mcp-Name",""))
                except (ValueError,UnicodeError):
                    name=None
                if not name or not isinstance(params,dict) or name!=params.get(names[method]):
                    return err(400,-32020,"Header mismatch")
            elif "Mcp-Name" in h.headers:
                return err(400,-32020,"Header mismatch")
        else:
            if version not in mcp.LEGACY:
                return err(400,-32022,"Unsupported protocol version",{"supported":mcp.SUPPORTED})
            record=self.session(sid,token)
            if not record:
                return err(404,-32600,"Session not found")
            if record[1]!=version:
                return err(400,-32600,"Protocol version mismatch")
            dispatcher.legacy_version,dispatcher.legacy_initialized=record[1:3]
            if method=="notifications/initialized" and "id" not in msg and isinstance(params,dict):
                self.session(sid,token,initialize=True)
                return self.response(h,202)
        # A step-up challenge is appropriate only for a valid request, not
        # an unauthenticated notification or unconfirmed write.
        if method=="tools/call" and "id" in msg and isinstance(params,dict):
            name=params.get("name")
            if name in ("workboard_list_messages","workboard_get_message","workboard_event_feed"):
                needed={READ,CONVERSATION_READ}
            elif name=="workboard_post_discussion":
                needed={READ,WRITE,CONVERSATION_READ,CONVERSATION_WRITE}
            elif isinstance(name,str) and name in {t["name"] for t in mcp.WRITE}:
                needed={READ,WRITE}
            else:
                needed=set()
            if not needed <= grant["scope"]:
                # Do not solicit expanded consent for malformed calls, missing
                # explicit confirmation, or an unfinished legacy handshake.
                try:
                    modern=dispatcher.meta(params,method)
                    if not modern and not dispatcher.legacy_initialized:
                        raise mcp.ProtocolError(-32600,"Initialize the legacy connection first")
                    if set(params)-{"name","arguments","_meta"}:
                        raise mcp.ProtocolError(-32602,"Invalid tool call")
                    args=params.get("arguments",{})
                    mcp.validate(args,mcp.ALL[name]["inputSchema"])
                    if WRITE in needed:
                        raw=mcp.compact_json(args)
                        if actual["role"] not in {"agent","owner"}:
                            return err(403,-32602,"Scoped role cannot authorize a write")
                        if (mcp.CREDENTIAL.search(raw) or any(x and x in raw for x in bridge.secrets) or
                                (name=="workboard_post_discussion" and mcp.CHAT_SECRET.search(raw))):
                            raise mcp.ToolFailure("Write arguments or scoped role are not authorized")
                except mcp.ProtocolError as exc:
                    return err(400,exc.code,str(exc))
                except mcp.ToolFailure:
                    return err(400,-32602,"Invalid or unconfirmed tool arguments")
                return self.challenge(h," ".join(sorted(needed|grant["scope"])),error="insufficient_scope")
        result=dispatcher.dispatch(msg)
        if result is None:
            return self.response(h,202)
        code=result.get("error",{}).get("code")
        return self.response(h,404 if version==mcp.MODERN and code==-32601 else 200,result)


class HostedBridge(mcp.Bridge):
    """Fixed in-process tool-to-domain adapter; never mint a REST bearer."""
    def __init__(self,handler,actual,grant,token):
        self.h=handler
        self.actual=actual
        self.grant=grant
        self.project=actual["project"]
        self.allow_write=WRITE in grant["scope"] and actual["role"] in {"agent","owner"}
        self.runner_state=self.task_id=self.lease=None
        self.secrets=(token,)

    def identity(self):
        # The outer update gate covers introspection, scope, auth and domain
        # operations. Domain also revalidates the actual human credential.
        return {**self.actual,"role":"agent" if self.allow_write else "viewer"}

    def available(self,identity):
        items=super().available(identity)
        # Existing grants with the original scopes retain their original
        # exact catalog. Collaboration requires independently consented scope.
        if CONVERSATION_READ not in self.grant["scope"]:
            items=[t for t in items if t["name"] not in
                   ("workboard_list_messages","workboard_get_message","workboard_event_feed")]
        if CONVERSATION_WRITE not in self.grant["scope"]:
            items=[t for t in items if t["name"]!="workboard_post_discussion"]
        return items

    def call(self,name,args):
        if name=="workboard_context":
            mcp.validate(args,mcp.ALL[name]["inputSchema"])
            return {**self.status(self.identity()),"context_available":False,
                    "filters_not_applied":bool(args),"reason":"Hosted connector exposes project overview, not worker lease context."}
        return super().call(name,args)

    def discussion_key(self,request_id):
        # Stable across OAuth reauthorization and credential replacement;
        # another client, member or project cannot share the same receipt.
        return "mcp."+hashlib.sha256(mcp.compact_json(
            ["hosted",self.grant["client_id"],self.actual["member_id"],self.project,request_id]).encode()).hexdigest()

    def req(self,method,suffix,body=None,params=None,request_id=None):
        chat_read=method=="GET" and (suffix=="/events/feed" or
            re.fullmatch(r"/tasks/T-[1-9][0-9]{0,11}/messages(?:/msg_[a-f0-9]{32})?",suffix))
        chat_write=method=="POST" and re.fullmatch(r"/tasks/T-[1-9][0-9]{0,11}/messages",suffix)
        if chat_read and CONVERSATION_READ in self.grant["scope"]:
            pass
        elif chat_write and self.allow_write and request_id and {CONVERSATION_READ,CONVERSATION_WRITE} <= self.grant["scope"]:
            # The only hosted collaboration mutation is an inert discussion.
            if (not isinstance(body,dict) or set(body)!={"type","body","message_key"}
                    or body["type"]!="discussion" or
                    body["message_key"]!=self.discussion_key(request_id.removeprefix("mcp:"))):
                raise mcp.ToolFailure("Hosted conversation is discussion-only.")
        elif method=="GET" and (suffix in ("/stats","/tasks") or re.fullmatch(r"/tasks/T-[1-9][0-9]{0,11}",suffix)):
            pass
        elif (method=="POST" and self.allow_write and request_id and
              (suffix=="/tasks" or re.fullmatch(r"/tasks/T-[1-9][0-9]{0,11}/comments",suffix))):
            pass
        else:
            raise mcp.ToolFailure("Hosted scope does not permit this operation.")
        parts=["projects",self.project]+suffix.strip("/").split("/")
        query={k:[str(v)] for k,v in (params or {}).items()}
        auth=self.h.server.auth
        key=None
        reserved=False
        # A stable member/project receipt namespace survives replacement of
        # the human bearer. It is never used for authorization or provenance.
        fence_principal="oauth-member:"+self.actual["member_id"]+":"+self.project
        try:
            self.h.server.update.assert_admission(method,parts)
            if chat_read:
                # The collaboration GET/feed routes are independently query-only
                # with current member/scope revalidation and no reaping/presence.
                return self.h.server.board.dispatch("GET",self.project,parts[2:],query,{},self.actual)
            if method=="GET":
                return self.h.server.board.hosted_snapshot(self.project,parts[2:],query,self.actual)
            if query:
                raise AuthError(400,"Hosted requests do not accept mutation query arguments")
            if chat_write:
                # The existing same-transaction message_key receipt is stronger
                # than a separate generic fence. Preserve atomic event+message.
                result=self.h.server.board.dispatch("POST",self.project,parts[2:],{},body,self.actual)
                if result.get("replayed") is False:
                    self.h.server.signal_agent_change()
                return result
            if method=="POST":
                key="oauth:"+hashlib.sha256(mcp.compact_json([self.grant["client_id"],self.actual["member_id"],self.actual["project"],request_id]).encode()).hexdigest()
                fingerprint=hashlib.sha256(json.dumps([method,parts,query,body],sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()
                cached=auth.reserve_request(fence_principal,key,fingerprint)
                if cached:
                    if cached[0]>=400:
                        raise mcp.ToolFailure("Scoped prior mutation failed.")
                    return cached[1]
                reserved=True
            data=self.h.server.board.hosted_request(self.project,parts[2:],body or {},self.actual)
            status=201 if parts[2:]==["tasks"] else 200
        except (AuthError,BoardError) as e:
            if reserved:
                auth.complete_request(fence_principal,key,e.status,{"error":"Scoped mutation rejected"})
            raise mcp.ToolFailure("Scoped Workboard operation rejected.") from None
        if reserved:
            auth.complete_request(fence_principal,key,status,data)
            self.h.server.signal_agent_change()
        return data
