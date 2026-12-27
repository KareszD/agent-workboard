"""Verify a disposable Compose browser session survives the existing CI recreate.

This is invoked explicitly by CI after it initializes its own temporary board.
The raw synthetic credential is read privately; cookie remains in memory.
Never run against an existing board or production Compose project.
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
from pathlib import Path
import subprocess
import urllib.error
import urllib.request


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--token-file", required=True, type=Path)
    parser.add_argument("--confirm-disposable-ci", action="store_true", required=True)
    args = parser.parse_args()
    if os.environ.get("CI") != "true":
        raise SystemExit("Container session smoke requires a disposable CI instance.")
    token = json.loads(args.token_file.read_text(encoding="utf-8"))["token"]
    origin = "http://127.0.0.1:8765"
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                         urllib.request.HTTPCookieProcessor(jar))

    def call(method, path, body=None, candidate=None, identity=None):
        headers = {"Accept":"application/json"}
        data = None
        if method=="POST":
            headers.update({"Origin":origin,"X-Workboard-Browser":"1","Content-Type":"application/json"})
            data=json.dumps(body).encode()
        if candidate:
            headers["Authorization"]="Bearer "+candidate
        if identity:
            headers["X-Workboard-Identity"]=identity
        request=urllib.request.Request(origin+"/api/v1"+path, data=data, headers=headers, method=method)
        try:
            response=opener.open(request,timeout=10)
        except urllib.error.HTTPError as error:
            response=error
        with response:
            return response.status,json.loads(response.read())

    code,result=call("POST","/session/login",{"remember":True},candidate=token)
    assert code==200,"Disposable Compose browser login failed"
    me=result["me"]["id"]
    assert result["session"]["persistent"] is True
    assert any(c.name=="awb_session" and c.path=="/api/v1/" and not c.discard for c in jar)
    assert call("GET","/me")[1]["id"]==me
    # Verify optional oversight defaults on an explicitly disposable project.
    assert call("POST","/projects",{"id":"oversight-ci","name":"Synthetic oversight CI"},identity=me)[0]==201
    def empty_oversight():
        status,policy=call("GET","/projects/oversight-ci/oversight/policy")
        assert status==200 and policy["provider_quota"]=="unknown"
        assert len(policy["subjects"])==1 and policy["subjects"][0]["reports"]==0
        assert all(v is None for v in policy["subjects"][0]["policy"].values())
        status,git=call("GET","/projects/oversight-ci/oversight/git")
        assert status==200 and git["configured_repositories"]==[] and git["events"]==[]
        assert git["provider_live_status"]=="unknown" and git["automatic_review"] is False
    empty_oversight()
    # Preserve the named data volume and enrolled immutable supervisor, as
    # the existing container CI already did after first-run initialization.
    env=dict(os.environ,BOARD_MANAGED_UPDATES="auto")
    subprocess.run(["docker","compose","up","--detach","--force-recreate","--wait","--wait-timeout","60"],
                   env=env,check=True)
    code,current=call("GET","/me")
    assert code==200 and current["id"]==me and current["session"]["persistent"] is True
    empty_oversight()
    assert call("POST","/session/logout",{},identity=me)[0]==200
    assert call("GET","/me")[0]==401
    print("Disposable Compose browser session survived recreation and was revoked at sign-out.")


if __name__=="__main__":
    main()
