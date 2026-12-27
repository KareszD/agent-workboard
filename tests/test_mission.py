"""Mission control: exercise the installed API and dependency-free CLI with disposable data."""
import json
import os
import sqlite3
import subprocess
import sys
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import test_overview as base

P="/projects/demo"
LIVE=P+"/overview/live"
ROOT=Path(__file__).resolve().parents[1]
class MissionTests(unittest.TestCase):
    setUp=base.OverviewTest.setUp
    stop=base.OverviewTest.stop
    put=base.OverviewTest.put
    call=base.OverviewTest.call
    ok=base.OverviewTest.ok
    new=base.OverviewTest.new
    action=base.OverviewTest.action
    history=base.OverviewTest.history
    snapshot=base.OverviewTest.snapshot

    def setup_claim(self):
        tid=self.new()
        lease=self.action(tid,"claim",self.a)["lease_id"]
        url=P+"/oversight/execution/"+tid
        data={"report_id":str(uuid.uuid4()),"lease_id":lease,"steps":[{"action":"test","outcome":"passed","count":3}]}
        return tid,url,data

    def test_scoped_report_live_wait_pagination_and_no_side_effects(self):
        tid,path,body=self.setup_claim()
        before=self.ok("GET",LIVE,self.viewer)
        ev=self.ok("POST",path,self.a,body)
        self.assertFalse(ev["replayed"])
        self.assertTrue(self.ok("POST",path,self.a,body)["replayed"])
        self.assertEqual(self.call("POST",path,self.a,{**body,"steps":[{"action":"test","outcome":"failed","count":3}]})[0],409)
        self.assertEqual(self.call("POST",path,self.a,{**body,"report_id":str(uuid.uuid4())})[0],429)
        snap=self.snapshot()
        for token,status in ((self.other,403),(None,401)):
            self.assertEqual(self.call("GET",LIVE,token)[0],status)
        waiting=self.ok("GET",P+"/events/wait?since="+str(before["cursor"])+"&timeout=0&limit=1",self.viewer)
        self.assertEqual(waiting["events"][0]["type"],"execution_reported")
        out=self.ok("GET",LIVE,self.viewer)
        row=out["events"][0]
        self.assertEqual((row["id"],row["task_id"],row["steps"]),(ev["event_id"],tid,body["steps"]))
        self.assertNotIn(body["report_id"],json.dumps(out))
        self.assertNotIn(body["lease_id"],json.dumps(out))
        self.assertEqual(out["workers"][0]["tasks"][0]["task_id"],tid)
        self.assertTrue(all(x["id"]<row["id"] for x in self.ok("GET",LIVE+"?before="+str(row["id"]),self.viewer)["events"]))
        self.assertEqual(self.snapshot(),snap)
        self.action(tid,"release",self.a,{"lease_id":body["lease_id"]})
        self.assertTrue(self.ok("POST",path,self.a,body)["replayed"])
        self.assertEqual(self.call("POST",path,self.a,{**body,"report_id":str(uuid.uuid4())})[0],409)

    def test_only_typed_counters_lease_fence_and_private_fields(self):
        tid,path,body=self.setup_claim()
        for token,status in ((self.viewer,403),(self.b,409),(self.other,403)):
            self.assertEqual(self.call("POST",path,token,body)[0],status)
        for override in ({"steps":[]},{"steps":[{"action":"test","outcome":"passed","count":True}]},
                         {"steps":[body["steps"][0]]*2},{"steps":[dict(body["steps"][0],command="not accepted")]},
                         {"prompt":"never stored"},{"report_id":"not a uuid"},{"runner_id":"mismatched"}):
            self.assertIn(self.call("POST",path,self.a,{**body,**override})[0],(400,409))
        self.history(tid,"checkpoint","sample","actor / private path",{"note":"private marker"})
        r=self.ok("GET",LIVE,self.viewer)
        self.assertNotIn("private",json.dumps(r))
        self.assertEqual(r["events"][0]["actor"],"Actor "+r["events"][0]["actor_key"][:6])
        self.assertEqual(self.call("GET",LIVE+"?before=-1",self.a)[0],400)
        self.assertEqual(self.call("GET",LIVE+"?before=2&before=4",self.a)[0],400)

    def test_independent_cli_and_detail_retention(self):
        tid,path,body=self.setup_claim()
        env={k:v for k,v in os.environ.items() if not k.startswith("BOARD_")}
        env.update(BOARD_URL=self.base.removesuffix("/api/v1"),BOARD_TOKEN=self.a,BOARD_PROJECT="demo",BOARD_LEASE=body["lease_id"])
        cmd=[sys.executable,"-B",str(ROOT/"boardctl.py"),"oversight","execution-report",tid,"--report-id",body["report_id"],"--step","test","passed","3"]
        for replay in (False,True):
            cli=subprocess.run(cmd,capture_output=True,text=True,env=env,timeout=12)
            self.assertEqual(cli.returncode,0,cli.stderr)
            self.assertEqual(json.loads(cli.stdout)["replayed"],replay)
        with closing(sqlite3.connect(self.db)) as c,c:
            c.execute("UPDATE workboard_execution_reports SET received=?",(time.time()-8*86400,))
        self.assertEqual(self.ok("GET",LIVE,self.viewer)["events"][0]["steps"],[])
        new={**body,"report_id":str(uuid.uuid4())}
        self.ok("POST",path,self.a,new)
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM workboard_execution_reports").fetchone()[0],1)
