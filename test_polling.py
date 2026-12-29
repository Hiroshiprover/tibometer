"""Synthetic input, native file events, no network or actual power changes."""
from contextlib import nullcontext
from datetime import date
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from exchange import export
from mac_events import Events, continuous_ms, sleep_between
from polling import Cadence, darkwake_summary, poll, record
from scan import scan, scan_changes
from store import database, now
from test_collection import line, meta, request, settings
from tibometer import collect


def current(event):
    return event.replace(b'2025-01-01T00:00:00.001Z',
                         time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime()).encode())


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.db, self.device = database(':memory:')
        self.addCleanup(self.db.close)
        self.client = Mock()
        self.client.read.return_value = {
            'rateLimits': {'limitId': 'codex', 'primary': {
                'windowDurationMins': 300, 'usedPercent': 12, 'resetsAt': 300}}}

    def test_sleep_and_coalescing(self):
        schedule = Cadence(self.db)
        t = schedule.poll
        self.assertEqual(schedule.decide(t, 0, 0), ('startup', False))
        schedule.finish(t, False, True)
        self.assertEqual(schedule.decide(t+24000, 12000, 1), (None, False))
        self.assertEqual(schedule.decide(t+25000, 0, 0), (None, False))
        self.assertEqual(schedule.decide(t+25000, 0, 1), ('usage', True))
        self.assertEqual(schedule.decide(t+25000, 5000, 1), ('resume', True))
        schedule.finish(t+25000, True, True)
        self.assertEqual(schedule.decide(t+55000, 15000, 10), (None, False))
        self.assertEqual(schedule.decide(t+85000, 0, 0), ('timer', False))
        self.assertEqual(schedule.decide(t+3600000, 3550000, 20), ('resume', False))
        schedule.finish(t+3600000, False, True)
        self.assertEqual(schedule.poll, t+3660000)
        self.assertEqual(sleep_between((0, 0), (3600000, 50000)), 3550000)
        self.assertEqual(sleep_between((0, 0), (40000, 39999)), 0)

    def test_storm_budget_and_failure(self):
        schedule = Cadence(self.db)
        t = schedule.poll
        calls, extras = [], []
        for tick in range(t, t+3600000, 1000):
            reason, extra = schedule.decide(tick, 10000, 12)
            if reason:
                calls.append(tick)
                if extra:
                    extras.append(tick)
                schedule.finish(tick, extra, True)
        self.assertTrue(0 < len(extras) <= 12)
        self.assertGreaterEqual(min(b-a for a,b in zip(calls,calls[1:])), 25000)
        self.assertGreaterEqual(min(b-a for a,b in zip(extras,extras[1:])), 300000)
        schedule.finish(t+3600000, False, False)
        self.assertEqual(schedule.decide(t+3659000, 10000, 1), (None, False))

    def test_no_stale_or_failed_observations(self):
        self.client.process = None
        self.assertEqual(poll(self.db,self.device,self.client,True)[0], 'cold')
        self.client.read.assert_not_called()
        self.client.process = object()
        with patch('polling.clocks', side_effect=[(0,0),(32000,1000)]):
            self.assertEqual(poll(self.db,self.device,self.client,True)[0], 'stale')
        self.client.read.side_effect = TimeoutError
        self.assertEqual(poll(self.db,self.device,self.client,True)[0], 'timeout')
        self.client.read.assert_called_with(timeout=4)
        self.assertEqual(self.db.execute('SELECT count(*) FROM quota_snapshots').fetchone()[0], 0)
        self.client.read.side_effect = None
        outcome, when, count = poll(self.db,self.device,self.client,False)
        self.assertEqual((outcome,count), ('ok',1))
        self.assertEqual(self.db.execute('SELECT timestamp_ms FROM quota_snapshots').fetchone()[0],when)

    def test_private_record_retention_and_restart(self):
        before = export(self.db)
        watcher = Mock(watches={},failed=0)
        for stamp in [now()-31*86400000, now()]:
            record(self.db,stamp,'resume','timeout',True,9000,1,2,3,stamp-10,4000,
                   None,None,watcher)
        self.assertEqual(self.db.execute('SELECT count(*) FROM local_polls').fetchone()[0],1)
        self.assertEqual(export(self.db),before)
        schedule = Cadence(self.db)
        self.assertGreater(schedule.eligible, continuous_ms()+290000)
        self.assertGreater(schedule.poll, continuous_ms()+20000)

    def test_power_log_overlap_requires_same_interval(self):
        watcher = Mock(watches={},failed=0)
        base = (now()//1000 - 200)*1000
        for seconds, observed in [(0,1), (12,13), (35,42)]:
            record(self.db,base+seconds*1000,'timer','ok',False,0,1,0,0,None,500,
                   base+observed*1000,1,watcher)
        def event(seconds, text):
            stamp = time.strftime('%Y-%m-%d %H:%M:%S +0000', time.gmtime(base//1000+seconds))
            return stamp+' '+text
        lines = [event(10,'DarkWake from sleep'),event(11,'Wake Requests'),
                 event(20,'Sleep Entering'),event(30,'DarkWake from sleep'),
                 event(40,'Wake FullWake'),event(50,'DarkWake incomplete')]
        result = darkwake_summary(self.db,lines)
        self.assertEqual(result['intervals'],2)
        self.assertEqual(result['attempts'],2)
        self.assertEqual(result['intervals_with_read'],1)

    def test_loop_merges_sleep_and_log_triggers(self):
        end = threading.Event()
        tick = [0,0]
        watcher = Mock(watches={},failed=0)
        def wait(delay, watch):
            if tick[0]:
                end.set()
                return []
            tick[:] = [32000, 2000]
            return [Path('synthetic.jsonl')]
        watcher.wait.side_effect = wait
        with patch('mac_events.Events') as events, \
                patch('mac_events.clocks',lambda:tuple(tick)), \
                patch('mac_events.lid_reader',return_value=lambda:int(bool(tick[0]))), \
                patch('mac_events.continuous_ms',lambda:tick[0]), \
                patch('polling.continuous_ms',lambda:tick[0]), \
                patch('tibometer.exclusive',return_value=nullcontext()), \
                patch('tibometer.scan',return_value={'errors':0,'invalid_lines':0}), \
                patch('tibometer.scan_changes',return_value=(3,31000)), \
                patch('tibometer.now',lambda:10000+tick[0]):
            events.return_value.__enter__.return_value = watcher
            collect(self.db,self.device,self.client,end)
        self.assertEqual(self.client.read.call_count,2)
        self.client.read.assert_called_with(timeout=4)
        self.assertEqual(self.db.execute('''SELECT trigger,extra,sleep_ms,lid_closed,
            new_usage,outcome FROM local_polls ORDER BY started_ms''').fetchall(),
            [('startup',0,0,0,0,'ok'),('resume',1,30000,1,3,'ok')])


class NativeTests(unittest.TestCase):
    def test_vnode_and_incremental_parse(self):
        with tempfile.TemporaryDirectory(prefix='codex-tibometer-') as tmp, Events() as events:
            db, device = database(':memory:')
            self.addCleanup(db.close)
            root = Path(tmp)
            day = root/'sessions'/date.today().strftime('%Y/%m/%d')
            day.mkdir(parents=True)
            path = day/'test.jsonl'
            path.write_bytes(meta()+settings()+request(2))
            recent = []
            scan(db, device, root, recent=recent)
            events.refresh(root,recent)
            self.assertEqual(events.failed, 0)
            with path.open('ab') as f:
                f.write(line('response_item',3,type='message',text='ignored'))
            self.assertEqual(scan_changes(db,device,events.wait(1000,True),root),(0,None))
            body = current(request(4,'new'))
            with path.open('ab') as f:
                f.write(body[:-4])
            self.assertEqual(scan_changes(db,device,events.wait(1000,True),root),(0,None))
            with path.open('ab') as f:
                f.write(body[-4:]+body)
            paths = events.wait(1000,True)
            self.assertIn(path, paths)
            self.assertEqual(scan_changes(db,device,paths,root)[0],1)
            self.assertEqual(scan_changes(db,device,paths,root),(0,None))
            new = day/'new.jsonl'
            new.write_bytes(meta()+settings()+current(request(5,'newer')))
            self.assertEqual(scan_changes(db,device,events.wait(1000,True),root)[0],1)
            with path.open('ab') as f:
                f.write(current(request(6,'review',model='codex-auto-review'))+request(7,'old'))
            self.assertEqual(scan_changes(db,device,events.wait(1000,True),root),(0,None))
            self.assertEqual(scan(db,device,root)['changed'],0)
            self.assertEqual(db.execute('SELECT count(*) FROM usage_events').fetchone()[0],5)
            self.assertEqual(events.wait(20,True),[])

    def test_idle_timer_and_descriptor_limit(self):
        with tempfile.TemporaryDirectory(prefix='codex-tibometer-') as tmp, Events() as events:
            root = Path(tmp)
            recent = []
            for n in range(40):
                path = root/f'{n}.jsonl'
                path.touch()
                recent.append((n,path,path.stat().st_ino))
            events.refresh(root,recent)
            self.assertEqual(len(events.watches),32)
            self.assertEqual(events.wait(25,False),[])
            events.refresh(root,[])
            self.assertEqual(len(events.watches),0)
