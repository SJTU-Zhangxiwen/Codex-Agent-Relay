"""Directed feedback: evidence from a frozen packet, OS pipe, and structured reply."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from relay.store import Store
from relay.scheduler import Scheduler


class Feedback(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.room = self.store.room(tmp.name, 'goal')['id']

    def run_id(self, **kw):
        return self.store.dispatch(self.room, 'antigravity', 'task', **kw)['id']

    def post(self, key, body='comment'):
        return self.store.post_feedback(key, body)['feedback_id']

    def finish(self, key, *ids, turn=1, **fields):
        self.store.finish(key, 'done', turn=turn, answer=json.dumps(dict(summary='ok',
            feedback_responses=[dict(feedback_id=f, response='checked') for f in ids], **fields)))

    def test_receipts_match_only_delivered_feedback_for_this_turn(self):
        a, b = self.run_id(), self.run_id()
        fa, fb = self.post(a), self.post(b)
        self.store.note(self.room, 'all', 'old note')
        p = self.store.claim('antigravity')['packet']; late = self.post(a, 'late')
        self.assertEqual(p['feedback'], [{'feedback_id':fa, 'body':'comment'}]); self.assertEqual(p['notes'][0]['body'], 'old note')
        self.assertEqual(self.store.get(a)['packet'], p)
        self.store.feedback_drained(a, 2)
        self.assertEqual(self.store.feedback_for(a)[0]['state'], 'packed')
        self.store.feedback_drained(a, 1)
        self.finish(a, fa, fb, late, fa)
        self.store = Store(self.store.folder)
        rows = self.store.get(a)['feedback']; self.assertEqual(self.store.feedback_for(a), rows)
        self.assertEqual([(r['state'], r['response']) for r in rows], [('responded','checked'), ('pending',None)])
        self.assertEqual(self.store.feedback_for(b)[0]['state'], 'pending')
        self.assertEqual(self.store.get(a)['handoff']['feedback_responses'], [{'feedback_id':fa,'response':'checked'}])
        with self.store.connection() as db:
            self.assertEqual(self.store._feedback_counts(db,a), dict(total=2, pending=1, packed=0, delivered=0, responded=1, forwarded=0))

    def test_atomic_forward_and_history(self):
        a = self.run_id(); fa, f2 = self.post(a), self.post(a)
        before = self.store.board(self.room)['runs']
        with self.assertRaises(ValueError): self.run_id(feedback_ids=[fa,'not-real'])
        self.assertEqual(self.store.board(self.room)['runs'], before)
        self.assertEqual(self.store.feedback_for(a)[0]['state'], 'pending')
        other = self.store.room(self.store.folder, 'other')['id']
        with self.assertRaises(ValueError): self.store.dispatch(other, 'claude', 'bad', feedback_ids=[fa])
        b = self.store.dispatch(self.room, 'claude', 'next', feedback_ids=[fa,fa])['id']
        self.store.forward_feedback(fa,b)  # retry
        self.assertEqual(self.store.feedback_for(a)[0]['forwarded_to_run_id'], b)
        self.assertEqual(self.store.claim('claude')['packet']['feedback'], [{'feedback_id':fa,'body':'comment'}])
        with self.assertRaises(ValueError): self.store.forward_feedback(f2,b)
        self.assertEqual(self.store.claim('antigravity')['packet']['feedback'][0]['feedback_id'], f2)
        with self.assertRaises(ValueError): self.run_id(feedback_ids=[f2])
        self.store.feedback_drained(a,1)
        with self.assertRaises(ValueError): self.run_id(feedback_ids=[f2])
        self.store.finish(a, 'failed', code='exit')
        c = self.run_id(feedback_ids=[f2]); src = self.store.feedback_for(a)[1]
        self.assertIsNotNone(src['delivered_at']); self.assertEqual(src['forwarded_to_run_id'], c)
        self.assertEqual(self.store.feedback_for(c)[0]['origin_run_id'], a)

    def test_backend_resume_does_not_credit_last_turn(self):
        a = self.run_id(); old = self.post(a); self.store.claim('antigravity'); self.store.feedback_drained(a,1)
        self.finish(a, backend_request={'task':'build'})
        new = self.post(a); ticket, = self.store.backend_requests(self.room); k=ticket['id']
        self.store.claim_backend(k,'parent'); self.store.attach_backend(k,'parent','worker'); self.store.complete_backend(k,'parent',{'summary':'done'})
        p=self.store.claim('antigravity')['packet']; self.assertEqual(p['feedback'],[{'feedback_id':new,'body':'comment'}])
        self.store.feedback_drained(a,1); self.finish(a,new,turn=1)
        self.assertEqual(self.store.feedback_for(a)[1]['state'],'packed')
        self.store.feedback_drained(a,2); self.finish(a,old,new,turn=2)
        self.assertEqual([f['state'] for f in self.store.feedback_for(a)], ['delivered','responded'])

    def test_scheduler_pipe_and_structured_result(self):
        a = self.run_id(); f = self.post(a); r = self.store.claim('antigravity')
        script = """import json,sys
p=json.loads(json.load(sys.stdin)['message']['content'].split('交接包：\\n')[-1]); f=p['feedback'][0]['feedback_id']
print(json.dumps({'event':'result','result':{'status':'SUCCESS','response':json.dumps({'summary':'ok','feedback_responses':[{'feedback_id':f,'response':'verified'}]})}}))"""
        from relay.cli import invocation
        payload=invocation('antigravity',r['packet'], True)[1]
        with patch('relay.cli.invocation',return_value=([sys.executable,'-X','utf8','-c',script],payload)):
            Scheduler(self.store)._run(r)
        row, = self.store.feedback_for(a); self.assertEqual((row['feedback_id'],row['response']), (f,'verified'))
        self.assertLessEqual(row['packed_at'], row['delivered_at']); self.assertLessEqual(row['delivered_at'], row['responded_at'])

    def test_missing_drain_or_unstructured_reply_is_not_ack(self):
        for drain,structured,state in [(False,True,'packed'),(True,False,'delivered')]:
            a=self.run_id(); f=self.post(a); self.store.claim('antigravity')
            if drain: self.store.feedback_drained(a,1)
            if structured: self.finish(a,f)
            else: self.store.finish(a,'done',answer='checked '+f)
            self.assertEqual(self.store.feedback_for(a)[0]['state'],state)

    def test_briefing_short_receipt_and_parent_owns_browser_acceptance(self):
        from relay.contract import BRIEFING
        self.assertIn('短回单', BRIEFING)
        self.assertIn('浏览器验收', BRIEFING)
        self.assertIn('remaining', BRIEFING)

    def test_wire_id_and_concurrent_forward_vs_claim(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        a = self.run_id(); item = self.store.post_feedback(a, 'race'); f = item['id']
        self.assertEqual(f, item['feedback_id'])
        b = self.store.dispatch(self.room, 'claude', 'follow')['id']
        barrier = Barrier(2)
        def forward():
            barrier.wait(5)
            try: self.store.forward_feedback(f,b)
            except ValueError: return False
            return True
        def claim():
            barrier.wait(5); return self.store.claim('antigravity')['packet']['feedback']
        with ThreadPoolExecutor(max_workers=2) as pool:
            moved = pool.submit(forward); original = pool.submit(claim).result(10)
        successor = self.store.claim('claude')['packet']['feedback']
        self.assertEqual((bool(original),bool(successor)), (not moved.result(), moved.result()))
        self.assertEqual(original + successor, [{'feedback_id':f,'body':'race'}])

    def test_broken_pipe_does_not_record_delivery_or_reply(self):
        a=self.run_id(); f=self.post(a); r=self.store.claim('antigravity')
        result = json.dumps({'event':'result','result':{'status':'SUCCESS','response':json.dumps(
            {'summary':'ok','feedback_responses':[{'feedback_id':f,'response':'pretend'}]})}})
        script = 'import os; os.close(0); print('+repr(result)+')'
        with patch('relay.cli.invocation',return_value=([sys.executable,'-c',script], b'z' * (4<<20))):
            Scheduler(self.store)._run(r)
        row, = self.store.feedback_for(a)
        self.assertEqual((row['state'],row['delivered_at'],row['response']), ('packed',None,None))
