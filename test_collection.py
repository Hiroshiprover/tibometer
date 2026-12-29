import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from rollout import millis
from scan import scan, ZSTD
from store import database, live_limits


def counts(total=15):
    return dict(input_tokens=total-5, cached_input_tokens=4, cache_write_input_tokens=0,
                output_tokens=5, reasoning_output_tokens=2, total_tokens=total)


def line(kind, n, **payload):
    return (json.dumps(dict(timestamp='2025-01-01T00:00:00.001Z', ordinal=n, type=kind,
                            payload=payload), separators=(',', ':'))+'\n').encode()


def meta(sid='child', **extra):
    return line('session_meta', 0, id=sid, thread_source='subagent', parent_thread_id='parent',
                session_id='root', base_instructions='sample prompt', **extra)


def settings(n=1, tier='priority', model='first'):
    return line('event_msg', n, type='thread_settings_applied', thread_id='child',
                thread_settings=dict(model=model, service_tier=tier, reasoning_effort='high',
                                     cwd='/fictional/job'))


def request(n, response='one', total=15, **extra):
    return line('token_usage_record', n, thread_id='child', response_id=response,
                turn_id='turn', usage=counts(total), **extra)


def snapshot(n, total, last=15):
    return line('event_msg', n, type='token_count',
                info=dict(last_token_usage=counts(last), total_token_usage=counts(total)),
                rate_limits={'limit_id': 'codex',
                             'primary': dict(window_minutes=300, used_percent=10, resets_at=500),
                             'secondary': dict(window_minutes=10080, used_percent=20, resets_at=800)})


class Collection(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='codex-tibometer-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / 'sessions' / 'synthetic.jsonl'
        self.path.parent.mkdir()
        self.db, self.device = database(self.root / 'db')
        self.addCleanup(lambda: self.db.close())

    def run_scan(self, replay=False):
        return scan(self.db, self.device, self.root, replay)

    def events(self):
        return self.db.execute('SELECT model, service_tier, total_tokens FROM usage_events ORDER BY rowid').fetchall()

    def test_incremental_restart_fork_compaction_and_move(self):
        prefix = (meta(subagent_history_start_ordinal=550) + meta('parent') + snapshot(2, 90) +
                  settings(3) + request(4) + snapshot(5, 15) + snapshot(6, 15))
        new = (request(7, 'two', 40, model='second') +
               line('compacted', 8, compaction_response_id='two', latest_token_usage_record=counts()) +
               snapshot(9, 15) + settings(10, 'default', 'third') +
               request(11, 'three', 25) + snapshot(12, 40))
        self.path.write_bytes(prefix + new[:20])
        self.run_scan()
        self.assertEqual(self.events(), [('first', 'priority', 15)])
        self.assertEqual(self.run_scan()['bytes'], 0)
        self.db.close()
        self.db, device = database(self.root / 'db')
        self.assertEqual(self.device, device)
        with self.path.open('ab') as stream:
            stream.write(new[20:])
        self.assertEqual(self.run_scan()['bytes'], len(new))
        archived = self.root/'archived_sessions'
        archived.mkdir()
        self.path.rename(archived / 'elsewhere.jsonl')
        self.run_scan()
        self.run_scan(True)
        self.assertEqual(self.events(), [('first', 'priority', 15), ('second', 'priority', 40),
                                         ('third', 'default', 25)])
        self.assertEqual(self.db.execute('select count(*) from quota_snapshots').fetchone()[0], 2)
        self.assertEqual(self.db.execute('select count(*) from local_compactions').fetchone()[0], 1)
        self.assertEqual(self.db.execute('select session_id,parent_session_id,turn_id from usage_events limit 1').fetchone(),
                         tuple(hashlib.sha256(s.encode()).hexdigest() for s in ('child','parent','turn')))
        raw = '\n'.join(self.db.iterdump())
        for marker in ('sample prompt', '/fictional/job', 'synthetic.jsonl', '"child"'):
            self.assertNotIn(marker, raw)

    def test_truncation_replacement_and_duplicate_response(self):
        self.path.write_bytes(meta()+settings()+request(2)+request(3)+request(4))
        self.run_scan()
        self.path.write_bytes(meta()+settings()+request(2,'second'))
        self.run_scan()
        self.path.write_bytes(meta()+settings(tier='default')+request(2,'larger-value')+request(3))
        self.run_scan()
        self.assertEqual(len(self.events()), 3)
        self.assertEqual(self.events()[-1][1], 'default')

    def test_legacy_counts_and_empty_snapshots(self):
        self.path.write_bytes(meta()+settings()+line('event_msg',1,type='task_started',turn_id='a')+
            snapshot(2,15)+snapshot(3,15)+snapshot(4,30)
            +line('event_msg',5,type='token_count',info=None)
            +line('event_msg',6,type='token_count',info={'total_token_usage':counts(42)})
            +snapshot(7,0)+snapshot(8,15))
        self.run_scan()
        self.assertEqual([r[2] for r in self.events()], [15,15,12,15])
        self.assertEqual(self.db.execute("select count(*) from usage_events where data_quality='derived'").fetchone()[0], 1)

    def test_unknowns_and_guardian(self):
        self.path.write_bytes(line('session_meta',0,id='child',thread_source='guardian_review')+
                              line('token_usage_record',1,response_id='test',
                                   usage={'total_tokens':12},model='codex-auto-review'))
        self.run_scan()
        row = self.db.execute('select agent_type,is_auto_review,input_tokens,turn_id,service_tier,data_quality from usage_events').fetchone()
        self.assertEqual(row, ('auto_review',1,None,None,None,'partial'))
        self.assertEqual(self.db.execute('select count(*) from usage_excluding_reviews').fetchone()[0],0)

    @unittest.skipUnless(ZSTD, 'zstd not found')
    def test_compressed_and_failed_read(self):
        body = meta()+settings()+request(2)
        self.path.write_bytes(body)
        self.run_scan()
        target = self.path.with_suffix('.jsonl.zst')
        self.path.unlink()
        target.write_bytes(b'damaged')
        self.assertEqual(self.run_scan()['errors'], 1)
        target.write_bytes(subprocess.check_output([ZSTD,'-qc'],input=body+request(3,'next')))
        self.assertEqual(self.run_scan()['errors'],0)
        self.assertEqual(len(self.events()), 2)
        self.assertEqual(self.run_scan()['bytes'],0)

    def test_quota_only_and_no_duplicate_alias(self):
        primary = dict(windowDurationMins=300,usedPercent=25,resetsAt=900)
        item = dict(limitId='codex',primary=primary,credits=dict(balance='0'))
        reply = dict(rateLimits=item, rateLimitsByLimitId={'codex':item,'other':dict(primary=primary)})
        for _ in range(2):
            self.assertEqual(live_limits(self.db,self.device,1,reply), 2)
        with self.assertRaises(ValueError):
            live_limits(self.db,self.device,2,{})
        self.assertEqual(self.db.execute('select resets_at_ms,credits_balance from quota_snapshots order by limit_id').fetchall(),
                         [(900000,0.0),(900000,None)])
        self.assertEqual(self.db.execute('select last_quota_success_ms from collector_status').fetchone()[0],1)
        self.assertEqual(millis('1970-01-01T08:00:00.001+08:00'),1)
