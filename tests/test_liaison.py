"""The native liaison is run metadata, not a CLI process or a backend worker."""
import json
from contextlib import closing
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from relay.store import Store
from test_backend_stdio import client


class LiaisonLedger(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name); self.s = Store(self.folder)
        self.room = self.s.room(str(self.folder), 'dispatch desk')['id']
        self.key = self.s.dispatch(self.room, 'antigravity', 'first')['id']

    def test_idempotent_binding_enrichment_and_conflicts(self):
        self.assertIsNone(self.s.get(self.key)['liaison'])
        first = self.s.bind_liaison(self.key, 'native-A')
        self.assertIsNone(first['nickname'])
        self.assertEqual(first, self.s.bind_liaison(self.key, 'native-A'))
        named = self.s.bind_liaison(self.key, 'native-A', 'ExampleLiaison')
        for nickname in ('ExampleLiaison', None):
            self.assertEqual(self.s.bind_liaison(self.key, 'native-A', nickname), named)
        for args in (('other', 'ExampleLiaison'), ('native-A', 'other'), ('  ', None)):
            with self.assertRaises(ValueError): self.s.bind_liaison(self.key, *args)
        with self.assertRaises(ValueError): self.s.bind_liaison('missing', 'native-A')
        self.assertEqual(self.s.state(self.key), 'queued')
        after = Store(self.folder); room = after.board(self.room)
        self.assertEqual(named, {'run_id':self.key,'native_id':'native-A','nickname':'ExampleLiaison'})
        self.assertEqual(after.get(self.key)['liaison'], named)
        self.assertEqual(room['runs'][0]['liaison'], named)
        self.assertEqual(sum(e['kind'].startswith('liaison_') for e in room['events']), 2)
        self.assertEqual(after.claim('antigravity')['id'], self.key)
        self.assertNotIn('native-A', str(after.get(self.key)['packet']))

    def test_one_winner_under_concurrent_bind_and_reuse_across_runs(self):
        barrier = threading.Barrier(2)
        def attempt(native_id):
            barrier.wait(timeout=5)
            try: return self.s.bind_liaison(self.key, native_id, 'Liaison')['native_id']
            except ValueError: return None
        with ThreadPoolExecutor(2) as pool:
            winners = [v for v in pool.map(attempt, ['left', 'right']) if v]
        self.assertEqual(len(winners), 1)
        other = self.s.room(str(self.folder),'another room')['id']
        next_key = self.s.dispatch(other, 'claude', 'second')['id']
        self.s.bind_liaison(next_key, winners[0])
        self.assertEqual([r['id'] for r in self.s.board(other)['runs']], [next_key])
        self.assertEqual(self.s.get(self.key)['liaison']['nickname'], 'Liaison')
        self.assertIsNone(self.s.get(next_key)['liaison']['nickname'])

    def test_existing_ledger_without_liaison_table_preserves_finished_run(self):
        self.s.claim('antigravity')
        self.s.finish(self.key, 'done', answer='{"summary":"original receipt"}', provider_id='provider-session')
        # This sandbox copy now has the old runs/events/backend schema, with a real receipt.
        with closing(sqlite3.connect(self.s.path)) as db:
            db.execute('DROP TABLE IF EXISTS run_liaisons'); db.commit()
        reopened = Store(self.folder); old = reopened.get(self.key)
        self.assertIsNone(old['liaison'])
        binding = reopened.bind_liaison(self.key, 'known-child', 'Known')
        actual = Store(self.folder).get(self.key)
        self.assertEqual({**old, 'liaison':binding}, actual)
        self.assertEqual((actual['state'],actual['provider_id']), ('done','provider-session'))
        self.assertIsNone(reopened.claim('antigravity'))


class LiaisonWire(unittest.IsolatedAsyncioTestCase):
    async def test_reconnect_without_redispatch_and_compact_watch(self):
        with tempfile.TemporaryDirectory() as wd:
            async with client(wd) as call:
                room = (await call('open_room', workspace=wd, goal='wire'))['id']
                key = (await call('dispatch', room_id=room, agent='antigravity', task='[demo:backend] ' + 'large context ' * 160))['id']
                brief = await call('read_run', run_id=key, compact=True, wait_seconds=15)
                self.assertEqual(brief['state'], 'waiting_backend'); self.assertIsNone(brief['liaison'])
                request = brief['request_id']; self.assertTrue(request)
                self.assertFalse({'answer','handoff','packet','assignment','task','backend_requests'} & brief.keys())
                bound = await call('bind_liaison', run_id=key, native_id='messenger', nickname='Liaison')
            async with client(wd) as call:
                board = await call('room_status', room_id=room)
                self.assertEqual([r['liaison'] for r in board['runs']], [bound])
                await call('claim_backend', request_id=request, owner='parent')
                await call('attach_backend', request_id=request, owner='parent', worker_id='backend-worker')
                await call('complete_backend', request_id=request, owner='parent', receipt={'summary':'verified receipt'})
                brief = await call('read_run', run_id=key, compact=True, wait_seconds=15)
                self.assertEqual(brief['state'], 'done'); self.assertTrue(brief['summary']); self.assertIsNone(brief.get('request_id'))
                full = await call('read_run', run_id=key, compact=True, include_packet=True, include_answer=True)
                self.assertEqual(full['liaison'], brief['liaison']); self.assertEqual(brief['liaison'], bound)
                self.assertEqual(full['backend_requests'][0]['worker_id'], 'backend-worker')
                self.assertTrue(full['answer']); self.assertEqual(full['packet']['turn'],2)
                self.assertLess(len(json.dumps(brief)), len(json.dumps(full)) // 2)
