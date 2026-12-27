"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const msg = text => { $("message").textContent = text; };
  let identity = null, consentId = null, busy = false;
  const manage = location.pathname.endsWith("/connections");
  const incoming = new URLSearchParams(location.search);
  const names = ["response_type","client_id","redirect_uri","resource","scope","state","code_challenge","code_challenge_method"];
  const args = {};
  if (!manage && ([...incoming.keys()].some(k => !names.includes(k)) || names.some(k => incoming.getAll(k).length !== 1))) {
    msg("Invalid connector authorization request. Return to your connector and try again."); return;
  }
  for (const name of names) args[name] = incoming.get(name);
  // Remove OAuth query from the visible URL after capturing it privately.
  history.replaceState(null, "", location.pathname);
  async function api(path, body, auth) {
    const headers = {"Accept":"application/json"};
    if (body !== undefined) {
      headers["Content-Type"]="application/json";
      headers["X-Workboard-Browser"]="1";
      if (identity) headers["X-Workboard-Identity"]=identity;
    }
    if (auth) headers.Authorization = "Bearer " + auth;
    const r = await fetch($("oauth-root").dataset.apiBase + path,{method:body===undefined?"GET":"POST",headers,credentials:"same-origin",cache:"no-store",body:body===undefined?undefined:JSON.stringify(body)});
    const data=await r.json();
    if (!r.ok) throw new Error(String(r.status));
    return data;
  }
  async function start() {
    try {
      const me = await api("me");
      if (me.credential_kind!=="human" || !me.project || !["viewer","agent","owner"].includes(me.role)) {
        identity=me.id;
        msg("Use a project-scoped human member credential for this connection.");
        $("login").hidden=false; return;
      }
      identity=me.id;
      if(manage) { await listGrants(); return; }
      const details=await api("oauth/begin",args);
      consentId=details.consent_id;
      for (const k of ["client","project","resource"]) $(k).textContent=details[k];
      const labels={"workboard:read":"Read project cards and status",
                    "workboard:request":"Create task requests and comments (explicit confirmation required)",
                    "workboard:conversation.read":"Read task conversations and compact project event pointers",
                    "workboard:conversation.write":"Post inert task discussion records (explicit confirmation required; no handoffs, mentions or wake)"};
      if(details.scopes.some(s=>!Object.hasOwn(labels,s)))throw Error("unsupported scope");
      $("scopes").textContent=details.scopes.map(s=>labels[s]).join("; ");
      $("login").hidden=true; $("consent").hidden=false;
      msg("Review this connection request.");
    } catch (e) {
      if (e.message==="401") { $("login").hidden=false; msg("Sign in to your Workboard member account first."); }
      else msg("Connection request is unavailable or not permitted. Return to your connector and try again.");
    }
  }
  $("login").addEventListener("submit",async e=>{
    e.preventDefault(); if(busy)return; busy=true;
    const key=$("credential").value; $("credential").value="";
    try { const result=await api("session/login",{remember:false},key); identity=result.me.id; await start(); }
    catch { msg("Sign-in failed. Check your project-scoped member token."); }
    finally { busy=false; }
  });
  async function listGrants() {
    const data=await api("oauth/grants");
    $("login").hidden=true; $("consent").hidden=true; $("connections").hidden=false;
    const target=$("grants"); target.replaceChildren();
    for (const grant of data.grants) {
      const row=document.createElement("li"), text=document.createElement("span");
      const status={revoked:"Revoked",credential_invalid:"Original member credential or client no longer authorized",
        awaiting_exchange:"Approved; waiting for token exchange",access_issued:"Access token issued",access_expired:"No current access token"}[grant.state]||"Status unavailable";
      text.textContent=grant.client+" - "+grant.scopes+" - "+status+" - Grant until "+new Date(grant.expires*1000).toLocaleString()+(grant.state==="access_issued"&&grant.access_expires?" - Access token until "+new Date(grant.access_expires*1000).toLocaleString():"");
      row.append(text);
      if(!grant.revoked) {
        const button=document.createElement("button");button.type="button";button.textContent="Revoke";
        button.addEventListener("click",async()=>{
          button.disabled=true;
          try { await api("oauth/revoke-grant",{grant_id:grant.id}); await listGrants(); }
          catch { msg("Revocation could not be verified. Reload and retry."); }
        });
        row.append(button);
      }
      target.append(row);
    }
    msg(data.grants.length?"Grant status reflects authorization and token expiry, not whether the connector is currently online.":"No connector grants for this project.");
  }
  async function finish(approve) {
    if(busy||!consentId)return; busy=true; $("approve").disabled=true; $("deny").disabled=true;
    try {
      const result=await api("oauth/consent",{consent_id:consentId,approve});
      // Server already validates registered redirect; independently ensure
      // callback exact origin/path from incoming registered request.
      const target=new URL(result.redirect), expected=new URL(args.redirect_uri);
      if(target.protocol!=="https:"||target.origin!==expected.origin||target.pathname!==expected.pathname)throw Error();
      location.assign(target.href);
    } catch { msg("Consent failed. Return to your connector and start again."); }
  }
  $("approve").addEventListener("click",()=>finish(true));
  $("deny").addEventListener("click",()=>finish(false));
  start();
})();
