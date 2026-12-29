import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import collector
import events

T = "2026-01-01T00:00:00.001Z"
META = {"id": "demo", "session_id": "family", "source": "cli"}


def usage(n=10):
    return dict(input_tokens=n, cached_input_tokens=3, cache_write_input_tokens=0,
                output_tokens=4, reasoning_output_tokens=2, total_tokens=n+4)


def event(kind, payload, ordinal=0, timestamp=T):
    return json.dumps(dict(type=kind, payload=payload, timestamp=timestamp, ordinal=ordinal),
                      ensure_ascii=False).encode() + b"\n"


def msg(kind, **kw):
    return event("event_msg", dict(type=kind, **kw))


def record(key, n=10, **kw):
    return event("token_usage_record", dict(response_id=key, usage=usage(n), turn_id="turn", **kw))


def count(total, last=None):
    return msg("token_count", info={"last_token_usage": last, "total_token_usage": total})


def settings(model, tier, effort="high"):
    return msg("thread_settings_applied", thread_settings=dict(
        model=model, service_tier=tier, reasoning_effort=effort))


class Local(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="test space ")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.db, self.dev = collector.connect(self.home)
        self.addCleanup(self.db.close)
        self.path = self.home / "sessions" / "d" / "x.jsonl"
        self.path.parent.mkdir(parents=True)
        self.state = {}

    def feed(self, *lines):
        with self.db:
            for line in lines:
                events.consume(self.db, self.dev, self.state, line)

    def rows(self, fields="*"):
        return self.db.execute(f"SELECT {fields} FROM usage_events ORDER BY rowid").fetchall()

    def scan(self, force=False):
        return collector.scan(self.db, self.dev, [self.home], force)


class Collection(Local):
    def test_incremental_truncate_move_and_restart(self):
        prefix = event("session_meta", {**META, "base_instructions": "private sample"})
        tail = record("模拟", model="gpt-6-astra")
        partial = tail.index("模".encode())+1
        self.path.write_bytes(prefix + record("one") + tail[:partial])
        self.scan()
        self.assertEqual(len(self.rows()), 1)
        self.db.close()
        self.db, device = collector.connect(self.home)
        self.addCleanup(self.db.close)
        self.assertEqual(self.dev, device)
        with self.path.open("ab") as fp:
            fp.write(tail[partial:])
        self.assertEqual(self.scan()["bytes"], len(tail))
        self.assertEqual(self.scan()["bytes"], 0)
        archived = self.home / "archived_sessions"
        archived.mkdir()
        self.path.rename(archived / "new.jsonl")
        self.scan()
        self.path.write_bytes(prefix + record("new"))
        self.scan()
        self.path.write_bytes(prefix + record("changed") + b"invalid\n")
        self.assertIn("malformed=1", self.scan()["error"])
        self.scan(True)
        self.assertEqual(len(self.rows()), 4)
        dump = "\n".join(self.db.iterdump())
        for text in ("private sample", str(self.home), "模拟"):
            self.assertNotIn(text, dump)

    def test_settings_compaction_repeat_and_identity(self):
        self.feed(event("session_meta", META), settings("gpt-6-sol", "priority"),
                  record("1"), count(usage(), usage()), count(usage(), usage()),
                  event("compacted", {"latest_token_usage_record": {"usage": usage()}}),
                  settings("gpt-6.3-astra", "default", "max"), record("2"), record("2"))
        self.assertEqual(self.rows("model,service_tier,reasoning_effort"),
                         [("gpt-6-sol","priority","high"),("gpt-6.3-astra","default","max")])
        h = lambda s: hashlib.sha256(s.encode()).hexdigest()
        self.assertEqual(self.rows("event_id")[0][0], h('["response-v1","'+h("demo")+'","'+h("1")+'"]'))

    def test_missing_reasoning_and_legacy(self):
        self.feed(event("session_meta", META), count({"total_tokens": 50}),
                  count({"total_tokens": 50}), count({"total_tokens": 67}),
                  count({"total_tokens": 3},usage()), count({"total_tokens": 9}))
        self.assertEqual(self.rows("total_tokens,input_tokens"), [(17,None),(6,None)])
        self.assertEqual(events.normalize({"output_tokens": 3, "reasoning_output_tokens": 5,
                                           "input_tokens": 10, "total_tokens": 18})[3], 8)

    def test_legacy_last_and_no_delta(self):
        self.feed(event("session_meta", META),count(usage(15),usage(15)),
                  count(usage(15),usage(15)),count(None,None),count(usage(30),usage()))
        self.assertEqual(self.rows("total_tokens"), [(19,), (15,)])

    def test_fork(self):
        self.feed(event("session_meta", dict(id="child", forked_from_id="root",
                       thread_source="subagent", subagent_history_start_ordinal=30)),
                  event("session_meta", dict(id="root")), record("inherited", thread_id="root"),
                  msg("thread_settings_applied", thread_id="child",
                      thread_settings={"model":"gpt-6-sol","service_tier":"priority"}),
                  record("own",thread_id="child"))
        self.assertEqual(self.rows("session_id,parent_session_id,agent_type,service_tier"),
                         [(events.digest("child"),events.digest("root"),"subagent","priority")])

    def test_mirrors_both_orders(self):
        def mirror(key):
            return msg("raw_response_completed", guardian={"model":"codex-auto-review"},
                       token_usage=usage(), response_id=key)
        self.feed(event("session_meta", META),mirror("a"),mirror("orphan"))
        parent = self.state
        self.state = {}
        self.feed(event("session_meta",dict(id="review",thread_source="guardian_review",
                                            parent_thread_id="demo",session_id="family")),
                  count(usage(90),usage(70)), record("a"),record("b"))
        self.state = parent
        self.feed(mirror("b"))
        self.assertEqual(self.rows("is_auto_review"), [(1,)]*3)
        self.assertEqual(len(self.rows("session_id")), 3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM non_review_usage").fetchone()[0],0)

    def test_quota_recovery_and_dedup(self):
        client = Mock()
        item = dict(limitId="codex",primary=dict(usedPercent=7,windowDurationMins=300,resetsAt=1800000000),
                    secondary=dict(usedPercent=9,windowDurationMins=10080))
        client.read.side_effect = [OSError("do not save"),dict(rateLimits=item,
                rateLimitsByLimitId=dict(codex=item,other=dict(credits={"balance":"0"})))]
        collector.poll(self.db,self.dev,client)
        self.assertEqual(self.db.execute("SELECT last_error FROM collector_status").fetchone()[0],"quota:OSError")
        collector.poll(self.db,self.dev,client)
        self.assertIsNone(self.db.execute("SELECT last_error FROM collector_status").fetchone()[0])
        self.assertEqual(self.db.execute("SELECT count(*) FROM quota_snapshots").fetchone()[0],3)

    def test_lock(self):
        with collector.exclusive(self.home):
            with self.assertRaises(OSError):
                with collector.exclusive(self.home):
                    self.fail()

    def test_zstd_archive(self):
        import ctypes as ct
        import streams
        payload = event("session_meta",META) + record("z") + event("response_item", {"text":"x"*400000})
        try:
            from compression import zstd
            blob = zstd.compress(payload)
        except ImportError:
            lib = streams.library()
            lib.ZSTD_compress.argtypes = [ct.c_void_p,ct.c_size_t,ct.c_void_p,ct.c_size_t,ct.c_int]
            lib.ZSTD_compress.restype = ct.c_size_t
            out = ct.create_string_buffer(len(payload)+1024)
            blob = out[:lib.ZSTD_compress(out,len(out),payload,len(payload),1)]
        arc = self.path.with_suffix(".jsonl.zst")
        arc.write_bytes(blob[:-1])
        self.assertIsNotNone(self.scan()["error"])
        self.assertEqual(self.rows(), [])
        arc.write_bytes(blob+blob)
        self.assertIsNone(self.scan()["error"])
        self.assertEqual(len(self.rows()),1)
        self.assertEqual(self.scan()["bytes"],0)


if __name__ == "__main__":
    unittest.main()
