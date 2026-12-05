"""The originating run is the address. A backend request is not a completed CLI run."""
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from relay.store import Store, handoff


class BackendRoundTrip(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve(); self.store = Store(self.folder / 'db')
        self.room = self.store.room(tmp.name, '做一个状态卡片', '独立测试目录')['id']
        self.assignment = dict(scope=['web/'], out_of_scope=['数据库'], context='前端只读',
                               deliverables=['卡片'], acceptance=['渲染真实状态'])
        self.key = self.store.dispatch(self.room, 'antigravity', '连接卡片', refs=['web/card.js'], assignment=self.assignment)['id']
        self.first = self.store.claim('antigravity')
        self.ask = dict(task='暴露阶段接口', blocker='卡片读不到阶段', refs=['store.py'], scope=['store.py'],
                        out_of_scope=['web/'], deliverables=['结构化阶段'], acceptance=['跑接口测试'])
        self.stub = dict(summary='已完成卡片骨架', changed_files=['web/card.js'], checks=['未运行测试'], remaining=['接口'], backend_request=self.ask)
        self.delivery = dict(summary='阶段接口已交付', changed_files=['store.py'], checks=['pytest: 2 passed'], remaining=[])

    def request(self):
        self.store.finish(self.key, 'done', answer=json.dumps(self.stub, ensure_ascii=False), provider_id='first', turn=1)
        return self.store.backend_requests(self.room)[0]['id']

    def test_one_run_two_turns_with_independent_lane_and_isolated_delivery(self):
        down = self.store.dispatch(self.room, 'claude', '消费最终前端', [self.key])['id']
        other = self.store.dispatch(self.room, 'antigravity', '独立任务')['id']
        same = self.store.room(str(self.folder), '另一个任务室')['id']
        self.assertEqual(self.first['packet']['assignment'], self.assignment)
        request = self.request()
        self.assertEqual(self.store.state(self.key), 'waiting_backend'); self.assertIsNone(self.store.get(self.key)['ended'])
        self.assertIsNone(self.store.claim('claude')); self.assertEqual(self.store.backend_requests(same), [])
        independent = self.store.claim('antigravity'); self.assertEqual(independent['id'], other)
        self.assertFalse(independent['packet'].get('backend_history')); self.store.finish(other, 'done', answer='ok')
        self.store = Store(self.folder/'db'); self.store.recover('antigravity')
        self.assertIsNone(self.store.claim('antigravity')); self.assertEqual(self.store.state(self.key), 'waiting_backend')
        claim = self.store.claim_backend(request, 'thread-a')
        self.assertTrue(claim['claimed_now']); self.assertIsNone(claim['worker_id'])
        for token in [self.ask['task'], self.ask['blocker'], 'store.py', '跑接口测试', str(self.folder), self.key]: self.assertIn(token, claim['prompt'])
        self.assertFalse(self.store.claim_backend(request, 'thread-a')['claimed_now'])
        with self.assertRaises(ValueError): self.store.claim_backend(request, 'different-thread')
        with self.assertRaises(ValueError): self.store.complete_backend(request, 'thread-a', self.delivery, ['独立核验通过'])
        self.store.attach_backend(request, 'thread-a', 'child-a'); self.store.attach_backend(request, 'thread-a', 'child-a')
        with self.assertRaises(ValueError): self.store.attach_backend(request, 'thread-a', 'wrong-child')
        self.store = Store(self.folder/'db'); self.assertFalse(self.store.claim_backend(request, 'thread-a')['claimed_now'])
        self.assertEqual(self.store.backend_requests(self.room)[0]['state'],'assigned')
        self.store.complete_backend(request, 'thread-a', self.delivery, ['独立核验通过']); self.assertEqual(self.store.state(self.key), 'queued')
        self.assertFalse(self.store.backend_requests(self.room)); self.assertIsNone(self.store.claim('claude'))
        resume = self.store.claim('antigravity'); self.assertEqual(resume['id'], self.key)
        self.assertEqual(resume['started'], self.first['started']); p=resume['packet']; self.assertEqual(p['turn'], 2)
        entry, = p['backend_history']; self.assertEqual(entry['request_id'], request); self.assertEqual(entry['worker_id'], 'child-a')
        self.assertEqual(entry['checkpoint']['changed_files'], ['web/card.js']); self.assertEqual(entry['request']['blocker'], self.ask['blocker'])
        self.assertEqual(entry['receipt']['verification'], ['独立核验通过']); self.assertEqual(entry['receipt']['checks'], self.delivery['checks'])
        self.store.complete_backend(request, 'thread-a', self.delivery, ['独立核验通过']); self.assertEqual(self.store.state(self.key), 'running')
        self.store.finish(self.key, 'done', answer='stale', turn=1); self.assertEqual(self.store.state(self.key), 'running')
        self.store.finish(self.key, 'done', answer='已验收卡片', turn=2); self.assertEqual(self.store.claim('claude')['id'], down)
        self.assertEqual(self.store.get(down)['packet']['upstream'][0]['handoff']['summary'], '已验收卡片')
        self.assertEqual(self.store.backend_requests(self.room, True)[0]['state'],'resolved')
        with self.assertRaises(ValueError): self.store.complete_backend(request, 'thread-a', {**self.delivery, 'summary':'别的交付'}, [])

    def test_concurrent_claims_and_cancellation_do_not_resurrect(self):
        request=self.request()
        with ThreadPoolExecutor(4) as pool:
            flags=list(pool.map(lambda _: self.store.claim_backend(request, 'parent')['claimed_now'], range(4)))
        self.assertEqual(flags.count(True),1); self.store.attach_backend(request,'parent','child-test')
        self.assertEqual(self.store.cancel(self.key)['workers_to_stop'],['child-test'])
        self.assertEqual(self.store.backend_requests(self.room,True)[0]['state'],'cancelled')
        with self.assertRaises(ValueError): self.store.complete_backend(request,'parent',self.delivery,[])
        self.assertIsNone(self.store.claim('antigravity'))

    def test_multiple_rounds_keep_distinct_requests(self):
        first=self.request(); self.store.claim_backend(first,'p'); self.store.attach_backend(first,'p','w1')
        self.store.complete_backend(first,'p',self.delivery,[]); self.store.claim('antigravity')
        self.store.finish(self.key,'done',answer=json.dumps({**self.stub,'summary':'新的卡点'}),turn=2)
        second=self.store.backend_requests(self.room)[0]['id']; self.assertNotEqual(first,second)
        self.store.complete_backend(first,'p',self.delivery,[]); self.assertEqual(self.store.state(self.key),'waiting_backend')
        self.store.claim_backend(second,'p'); self.store.attach_backend(second,'p','w2'); self.store.complete_backend(second,'p',self.delivery,[])
        p=self.store.claim('antigravity')['packet']; self.assertEqual([x['request_id'] for x in p['backend_history']], [first,second]); self.assertEqual(p['turn'],3)

    def test_explicit_broken_request_is_not_success_and_legacy_is_preserved(self):
        self.store.finish(self.key,'done', answer='{"summary":"缺接口","backend_request":{"typo":"oops"}}')
        r=self.store.get(self.key); self.assertEqual((r['state'],r['error_code']), ('failed','invalid_backend_request')); self.assertIn('typo',r['answer'])
        self.assertEqual(handoff('原先的纯文本')['format'],'text'); self.assertEqual(handoff('{"summary":"老结果","questions":["旧问题"]}')['questions'],['旧问题'])
    def test_two_waiting_gemini_runs_receive_only_their_own_reply(self):
        a=self.request(); other=self.store.dispatch(self.room,'antigravity','另一个缺接口的任务')['id']
        self.store.claim('antigravity'); self.store.finish(other,'done',answer=json.dumps({**self.stub,'summary':'另一单'}))
        b=next(x['id'] for x in self.store.backend_requests(self.room) if x['run_id']==other)
        for key in (a,b): self.store.claim_backend(key,'p'); self.store.attach_backend(key,'p','worker-'+key)
        self.store.complete_backend(b,'p',{**self.delivery,'summary':'only-for-B'},['verify-B'])
        second=self.store.claim('antigravity');self.assertEqual(second['id'],other)
        self.assertNotIn(a, str(second['packet'])); self.assertEqual(self.store.state(self.key),'waiting_backend')
        self.store.finish(other,'done',answer='B'); self.store.complete_backend(a,'p',{**self.delivery,'summary':'only-for-A'},['verify-A'])
        first=self.store.claim('antigravity'); self.assertNotIn('only-for-B', str(first['packet']))
        self.assertEqual([x['request_id'] for x in first['packet']['backend_history']], [a])

    def test_unlaunched_claim_can_be_released_after_reconciliation(self):
        key=self.request(); self.store.claim_backend(key,'p1')
        with self.assertRaises(ValueError): self.store.release_backend_claim(key,'p2')
        self.assertEqual(self.store.release_backend_claim(key,'p1')['state'],'pending')
        self.assertTrue(self.store.claim_backend(key,'p2')['claimed_now']); self.store.attach_backend(key,'p2','w2')
        with self.assertRaises(ValueError): self.store.release_backend_claim(key,'p2')

    def test_existing_v2_ledger_opens_without_rewriting_frozen_packets(self):
        import sqlite3
        from relay.store import SCHEMA
        old=self.folder/'v2';old.mkdir(); path=old/'relay.sqlite3'
        with sqlite3.connect(path) as db:
            db.executescript(SCHEMA)
            db.execute('INSERT INTO rooms VALUES(?,?,?,?,?)',('old-room','历史目标',str(self.folder),'',1))
            db.execute('''INSERT INTO runs(id,room,agent,task,parents,refs,state,created,packet,handoff,answer)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)''',('old-run','old-room','antigravity','历史工单','[]','[]','done',1,'{"task":"旧快照"}','{"summary":"旧结论"}','旧回执'))
        db.close(); store=Store(old); row=store.get('old-run'); self.assertEqual((row['packet'],row['answer']),({'task':'旧快照'},'旧回执'))
        self.assertEqual(row['backend_requests'],[]); self.assertEqual(store.backend_requests('old-room'),[])
        new=store.dispatch('old-room','antigravity','新工单',['old-run'])['id']; self.assertEqual(store.claim('antigravity')['id'],new)
        self.assertEqual(store.get(new)['packet']['upstream'][0]['handoff'],{'summary':'旧结论'})
    def test_same_run_retains_original_notes_after_room_notes_scroll_away(self):
        self.store.finish(self.key,'done',answer='first');self.store.note(self.room,'antigravity','这条初始约定必须保留')
        key=self.store.dispatch(self.room,'antigravity','下一单')['id'];self.store.claim('antigravity');self.store.finish(key,'done',answer=json.dumps(self.stub))
        request=self.store.backend_requests(self.room)[0]['id'];self.store.claim_backend(request,'p');self.store.attach_backend(request,'p','w')
        for i in range(16): self.store.note(self.room,'antigravity','新消息'+str(i))
        self.store.note(self.room,'claude','不应看到');self.store.complete_backend(request,'p',self.delivery,[])
        pack=self.store.claim('antigravity')['packet']; bodies=[n['body'] for n in pack['notes']];self.assertIn('这条初始约定必须保留',bodies)
        self.assertIn('新消息15',bodies); self.assertNotIn('不应看到',bodies); self.assertEqual(len(bodies),len(set(bodies)))
        self.assertEqual(self.store.attach_backend(request,'p','w')['state'],'resolved')
