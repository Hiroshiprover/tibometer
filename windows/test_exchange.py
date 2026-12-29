"""All Git tests use a temporary local repository, no account or network."""
import gzip
import json
import subprocess
import unittest

import events
import exchange
import export_v1 as v1
from test_collector import Local, META, event, record, settings


class Export(Local):
    def add(self, key="one"):
        self.feed(event("session_meta", META),settings("gpt-6.3-astra","default"),record(key))

    def test_privacy(self):
        self.add()
        bad = ("fake@example.invalid", "Z:" + chr(92) + "mock project",
               "sk-" + "invalid-example", "not-a-known-value")
        with self.db:
            self.db.execute("""UPDATE usage_events SET model=?,service_tier=?,reasoning_effort=?,
                               device_id=?,cache_write_input_tokens=NULL""", bad)
        files, _ = exchange.export(self.db)
        self.assertEqual(files, exchange.export(self.db)[0])
        path, blob = next(iter(files.items()))
        self.assertRegex(path, r"^v1/[0-9]+\.jsonl\.gz$")
        self.assertEqual(blob[:10], bytes([31,139,8,0,0,0,0,0,2,255]))
        text = gzip.decompress(blob).decode("utf-8")
        self.assertTrue(text.startswith('{"v":1,"kind":"usage"'))
        self.assertNotIn("\r",text)
        for token in (*bad,self.dev,events.digest("demo"),events.digest("turn")):
            self.assertNotIn(token, text+path+exchange.SUBJECT)
        row = v1.decode(path,blob)[0]
        for key in ("model","tier","effort"):
            self.assertEqual(row[key],"unknown")
        self.assertIsNone(row["cache_write"])
        for key, value in (("review",1), ("bucket",False), ("input",True), ("model","unexpected"),
                           ("requests",0),("cached",101),("prompt",bad[0]),("output",1.2)):
            with self.assertRaises(ValueError):
                v1.valid({**row,key:value},row["bucket"]//288)
        with self.assertRaises(ValueError):
            v1.decode(path,gzip.compress(text.replace('{"v":1','{"v":1,"v":1').encode(),mtime=0))
        with self.assertRaises(ValueError):
            v1.decode("v1/7.jsonl.gz",blob)
        with self.assertRaises(ValueError):
            v1.decode(path,blob+blob)
        with self.assertRaises(ValueError):
            v1.decode(path,v1.encode([row,row],row["bucket"]//288))

    def test_utc_reset_and_unknown(self):
        self.add()
        self.add("two")
        self.feed(record("review",model="codex-auto-review"))
        base = 86400000
        with self.db:
            self.db.execute("UPDATE usage_events SET timestamp_ms=?", (base,))
            self.db.execute("UPDATE usage_events SET cached_input_tokens=NULL WHERE rowid=2")
            for second, used, reset in [(1,91,120),(70,98,120),(121,0,600),(150,3,600),(301,7,600)]:
                events.snapshots(self.db,self.dev,base+second*1000,"codex_rollout",{
                    "limit_id":"codex","credits":{"balance":"4321"},
                    "primary":{"window_minutes":300,"used_percent":used,"resets_at":86400+reset}})
            events.snapshots(self.db,self.dev,base-1,"codex_rollout",{
                "limit_id":"other","primary":{"window_minutes":300,"used_percent":12}})
        files, excluded = exchange.export(self.db)
        self.assertEqual(excluded,1)
        self.assertEqual(list(files),["v1/1.jsonl.gz"])
        rows = v1.decode(*next(iter(files.items())))
        self.assertEqual([r["kind"] for r in rows],["usage"]*2+["quota"]*3)
        self.assertTrue(rows[0]["review"])
        self.assertEqual(rows[1]["requests"],2)
        self.assertEqual(rows[1]["input"],20)
        self.assertIsNone(rows[1]["cached"])
        self.assertEqual([(r["bucket"],r["used_percent"],r["reset_bucket"]) for r in rows[2:]],
                         [(288,98,288),(288,3,290),(289,7,290)])
        self.assertNotIn("4321",str(rows))
        self.assertFalse(exchange.enabled(self.home))

    def test_local_git(self):
        self.add()
        remote = self.home / "mock.git"
        path = self.home / "exchange repo"
        store = exchange.Store(path,remote)
        git = store.git
        git("init","--bare","-b","main",str(remote))
        empty = git("mktree",data=b"").strip().decode()
        root = git("commit-tree",empty,"-m","Synthetic fixture").strip().decode()
        git("push",str(remote),root+":refs/heads/main")
        self.assertEqual(exchange.sync(self.db,path,remote),
                         {"published":True,"peer":False,"excluded":0})
        first = store.heads()[exchange.OWN]
        info = git("log","-1","--format=%an|%ae|%cn|%ce|%s|%ai",first).decode().strip()
        self.assertTrue(info.startswith("Tibometer||Tibometer||Update aggregate blocks|"),info)
        self.assertTrue(info.endswith("+0000"),info)
        self.assertEqual(git("rev-list","--count",first).strip(),b"1")
        self.assertFalse(exchange.sync(self.db,path,remote)["published"])
        # A fixture producer stands in for Mac. It never touches a real remote.
        git("push",str(remote),first+":"+exchange.PEER)
        for _ in range(2):
            result = exchange.sync(self.db,path,remote)
            self.assertTrue(result["peer"])
            self.assertFalse(result["published"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM peer_stats").fetchone()[0],1)
        self.assertEqual(len(self.rows()),1)
        self.add("late")
        with self.assertRaises(subprocess.CalledProcessError):
            exchange.sync(self.db,path,self.home / "unreachable.git")
        self.assertTrue(exchange.sync(self.db,path,remote)["published"])
        second = store.heads()[exchange.OWN]
        self.assertNotEqual(first,second)
        self.assertEqual(store.heads()[exchange.PEER],first)
        self.assertEqual(store.heads()["refs/heads/main"],root)
        git("push",str(remote),second+":"+exchange.PEER)
        self.assertFalse(exchange.sync(self.db,path,remote)["published"])
        saved = self.db.execute("SELECT row_json FROM peer_stats").fetchall()
        self.assertEqual([json.loads(r[0])["requests"] for r in saved],[2])
        self.assertEqual(len(self.rows()),2)
        files = store.fetch(exchange.OWN,second)
        self.assertEqual({k: store.read(v) for k,v in files.items()},exchange.export(self.db)[0])


if __name__ == "__main__":
    unittest.main()
