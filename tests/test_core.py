"""Run with: python -B -m unittest discover -s tests -v  (from the project directory)."""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from relay.store import Store, handoff
from relay.cli import child_env, Events, RunError, diagnostic, executable, invocation, invoke
from relay.scheduler import lane_lock


class Workspace(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="relay test ")
        self.addCleanup(tmp.cleanup)
        self.w = tmp.name
        self.s = Store(Path(self.w)/"data")
        self.room = self.s.room(self.w,"共同目标","使用中文")['id']

    def test_agy_manager_network_settings_are_child_only(self):
        with patch.dict(os.environ, {"HTTP_PROXY": "http://existing", "NO_PROXY": "localhost"}, clear=True):
            self.assertIsNone(child_env('antigravity'))
            os.environ['RELAY_AGY_PROXY'] = 'http://approved-proxy'
            env = child_env('antigravity')
            for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'):
                self.assertEqual(env[key], 'http://approved-proxy')
            self.assertEqual(env['NO_PROXY'], 'localhost')
            self.assertEqual(env['NODE_USE_ENV_PROXY'], '1')
            self.assertEqual(os.environ['HTTP_PROXY'], 'http://existing')
            self.assertIsNone(child_env('claude'))
            self.assertIsNone(child_env('antigravity', demo=True))
        self.assertEqual(diagnostic('antigravity', 'FAILED_PRECONDITION (code 400): User location is not supported for the API use.').code, 'unsupported_location')
        self.assertEqual(diagnostic('antigravity', 'FAILED_PRECONDITION (code 400): another reason').code, 'cli_error')

    def test_context_is_frozen_at_claim_and_does_not_leak_between_agents(self):
        a = self.s.dispatch(self.room,"claude","先分析")['id']
        b = self.s.dispatch(self.room,"antigravity","再复核",[a],["src/a b.py"])['id']
        self.s.note(self.room,"all","双方共享")
        self.s.note(self.room,"antigravity","只给 AG")
        self.assertIsNone(self.s.claim("antigravity"))
        self.assertEqual([n['body'] for n in self.s.claim("claude")['packet']['notes']], ["双方共享"])
        self.s.note(self.room,"all","中途补充")
        self.s.finish(a,"done",answer='```json\n{"summary":"结论 A","evidence":["a.py:4"]}\n```')
        p = self.s.claim("antigravity")['packet']
        self.assertEqual(p['refs'],["src/a b.py"])
        self.assertEqual(p['upstream'][0]['id'],a)
        self.assertEqual(p['upstream'][0]['handoff']['evidence'],["a.py:4"])
        self.assertEqual([n['body'] for n in p['notes']], ["双方共享","只给 AG","中途补充"])
        self.assertEqual(len(Store(self.s.folder).get(a)['packet']['notes']),1)
        self.assertEqual(self.s.get(b)['packet'],p)

    def test_board_separates_waiting_for_parent_from_waiting_for_lane(self):
        a = self.s.dispatch(self.room, 'claude', '先设计')['id']
        b = self.s.dispatch(self.room, 'antigravity', '然后复核', [a])['id']
        rows = lambda: {r['id']:r for r in self.s.board(self.room)['runs']}
        self.assertEqual(rows()[b]['waitingFor'], [a]); self.assertEqual(rows()[a]['waitingFor'], [])
        self.s.claim('claude'); self.s.finish(a, 'done', answer='ok')
        self.assertEqual((rows()[b]['state'],rows()[b]['parents'],rows()[b]['waitingFor']), ('queued',[a],[]))

    def test_failed_parent_blocks_descendant_not_bucket(self):
        a = self.s.dispatch(self.room,"claude","A")['id']
        b = self.s.dispatch(self.room,"antigravity","B",[a])['id']
        c = self.s.dispatch(self.room,"antigravity","independent")['id']
        self.s.cancel(a)
        self.assertEqual(self.s.claim("antigravity")['id'], c)
        self.assertEqual(self.s.get(b)['error_code'],'dependency')

    def test_recovery_and_queue_cancellation(self):
        a = self.s.dispatch(self.room,"claude","A")['id']
        b = self.s.dispatch(self.room,"antigravity","B")['id']
        self.s.claim('claude'); self.s.recover('claude')
        self.assertEqual(self.s.state(a),'interrupted')
        self.assertEqual(self.s.cancel(b)['state'],'cancelled')
        self.assertIsNone(self.s.claim('antigravity'))

    def test_locks_and_room_isolation(self):
        with lane_lock(self.s.folder/'test.lock') as one, lane_lock(self.s.folder/'test.lock') as two:
            self.assertTrue(one); self.assertFalse(two)
        with lane_lock(self.s.folder/'test.lock') as third: self.assertTrue(third)
        a = self.s.dispatch(self.room,'claude','A')['id']
        other = self.s.room(self.w,'另一间')['id']
        with self.assertRaises(ValueError): self.s.dispatch(other,'antigravity','B',[a])
        with self.assertRaises(ValueError): self.s.get('unknown')

    def test_room_summary_and_run_detail_agree_without_mixing_rooms(self):
        other = self.s.room(self.w, '另一间')['id']
        key = self.s.dispatch(self.room, 'antigravity', '同名任务')['id']
        self.s.dispatch(other, 'claude', '同名任务')
        note = self.s.note(self.room, 'antigravity', '本室验收')
        self.s.note(other, 'all', '另一间的留言')
        self.assertEqual(self.s.claim('antigravity')['id'], key)
        answer = json.dumps({'summary': '完成核对', 'evidence': ['fixture']}, ensure_ascii=False)
        self.s.finish(key, 'done', answer=answer)

        board = self.s.board(self.room)
        self.assertEqual(board['room']['id'], self.room)
        self.assertEqual([r['id'] for r in board['runs']], [key])
        self.assertEqual([n['id'] for n in board['notes']], [note['note_id']])
        self.assertEqual({e['run'] for e in board['events'] if e['run']}, {key})
        # The persisted MCP summary should agree after reopening the ledger, too.
        self.assertEqual(Store(self.s.folder).board(self.room), board)
        row, = board['runs']
        detail = self.s.get(key, with_packets=True, with_answers=True)
        for field in ('id', 'agent', 'task', 'state', 'parents', 'handoff'):
            self.assertEqual(row[field], detail[field], field)
        self.assertEqual((row['state'], row['handoff']['summary']), ('done', '完成核对'))
        self.assertNotIn('packet', row)
        self.assertNotIn('answer', row)
        self.assertEqual(detail['answer'], answer)
        self.assertEqual([n['body'] for n in detail['packet']['notes']], ['本室验收'])


class Adapters(unittest.TestCase):
    def test_official_input_shapes_and_shell_characters(self):
        task="中文\n\"& | %PATH% --help\""*3000
        for agent in ('claude','antigravity'):
            cmd,body=invocation(agent,{'task':task},True)
            self.assertNotIn(task,cmd)
            if agent=='antigravity':
                event=json.loads(body); self.assertEqual(event['event'],'user'); text=event['message']['content']
                self.assertIn('--input-format',cmd)
            else:
                self.assertIn('-p',cmd); text=body.decode()
            self.assertEqual(json.loads(text.split('交接包：\n')[1])['task'],task)

    def test_final_event_and_tools_no_private_payloads(self):
        texts=[]; a=Events('antigravity',texts.append)
        a.feed({'event':'step_update','step_update':{'step_type':'thinking','content':'private'}})
        tool={'event':'step_update','step_update':{'step_index':3,'step_type':'tool','tool_name':'view_file','content':'private'}}
        a.feed(tool);a.feed(tool);a.feed({'event':'result','result':{'status':'SUCCESS','response':'ok','conversation_id':'c'}})
        self.assertEqual((a.answer,a.session,texts),('ok','c',['调用工具 · view_file']))
        c=Events('claude',texts.append);c.feed({'type':'assistant','message':{'content':[{'type':'tool_use','id':'x','name':'Read','input':'private'}]}})
        c.feed({'type':'result','subtype':'success','result':'ok','session_id':'s'});self.assertEqual(c.session,'s');self.assertNotIn('private',str(texts))

    def test_plain_text_or_structured_handoff(self):
        self.assertEqual(handoff('normal answer')['summary'],'normal answer')
        self.assertEqual(handoff('{"summary":"ok","decisions":"yes"}')['decisions'],['yes'])
        self.assertEqual(handoff('[1]')['format'],'text')

    def test_failures_and_auth_hint(self):
        self.assertEqual(diagnostic('claude','Not logged in · Please run /login').code,'needs_login')
        self.assertEqual(diagnostic('antigravity','unknown flag --mode').code,'cli_version')
        with patch.dict(os.environ,{'RELAY_AGY_BIN':'missing.exe'}), self.assertRaises(RunError): executable('antigravity')

    def test_runner_cancel_timeout_exit_and_missing_terminal_result(self):
        r={'agent':'claude','packet':{'workspace':str(Path.cwd())}}
        def call(script,stop=lambda:None,timeout=8):
            with patch('relay.cli.invocation',return_value=([sys.executable,'-c',script],b'')):
                return asyncio.run(invoke(r,lambda _:None,stop,timeout=timeout))
        for script,reason,limit,code in [
            ('import time; time.sleep(12)',lambda:'cancelled',8,'cancelled'),
            ('import time; time.sleep(12)',lambda:None,.2,'timeout'),
            ('import sys; print("not logged in",file=sys.stderr); sys.exit(1)',lambda:None,6,'needs_login'),
            ('print("ordinary log")',lambda:None,6,'no_result'),
            ('print(\'{"type":"result","subtype":"error_during_execution","is_error":true,"result":"oops"}\')',lambda:None,6,'cli_error')]:
            with self.subTest(code=code), self.assertRaises(RunError) as err: call(script,reason,limit)
            self.assertEqual(err.exception.code,code)


if __name__=='__main__': unittest.main()
