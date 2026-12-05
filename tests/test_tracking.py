"""Contract tests, including the documented public headless envelopes (no model calls)."""
import json
import tempfile
import unittest
from pathlib import Path
from relay.cli import Events, invocation
from relay.store import Store

class PublicProtocol(unittest.TestCase):
    def test_neon_stream_whitelists_only_public_reply_tool_name_and_reported_model(self):
        history=[]; tools=[]; e=Events('antigravity',tools.append,lambda k,v:history.append((k,v)))
        e.feed({'event':'init','init':{'model':'reported-neon','tools':['hidden setup']}})
        def step(i,t,**kw): e.feed({'event':'step_update','step_update':{'step_index':i,'step_type':t,**kw}})
        step(0,'thinking',state='DONE',text_delta='private reasoning'); step(1,'agent_response',state='ACTIVE',text_delta='中');step(1,'agent_response',state='DONE',text_delta='文')
        for state in ('ACTIVE','DONE'): step(2,'tool',state=state,tool_name='read_file',tool_info={'parameters':{'private':'do-not-copy'},'output':'raw output'})
        e.feed({'event':'result','result':{'conversation_id':'session','status':'SUCCESS','response':'final'}})
        self.assertEqual(history,[('model','reported-neon'),('public_text','中文')]); self.assertEqual(tools.count('调用工具 · read_file'),1)
        self.assertEqual((e.session,e.answer),('session','final'))

    def test_claude_model_changes_and_public_only(self):
        history=[]; e=Events('claude',lambda _:None,lambda k,v: history.append((k,v)))
        e.feed({'type':'system','subtype':'init','model':'first'})
        e.feed({'type':'assistant','message':{'model':'actual','content':[{'type':'thinking','thinking':'private'},{'type':'text','text':'hello'},{'type':'tool_use','input':{'secret':1}}]}})
        self.assertEqual(history,[('model','first'),('model','actual'),('public_text','hello')])

    def test_model_effort_are_separate_arguments_for_both_providers(self):
        for agent in ('claude','antigravity'):
            cmd,_=invocation(agent,{'requested_model':'target-model','reasoning_effort':'high'},True)
            self.assertEqual(cmd[cmd.index('--model')+1],'target-model');self.assertEqual(cmd[cmd.index('--effort')+1],'high')
            cmd,_=invocation(agent,{},True); self.assertNotIn('--model',cmd)

class TranscriptRoundTrip(unittest.TestCase):
    def test_default_without_native_agent_tracks_changes_while_running_and_rebuilds(self):
        with tempfile.TemporaryDirectory() as wd:
            store=Store(wd); room=store.room(wd,'共同目标')['id']; run=store.dispatch(room,'antigravity','工单文本',model='requested-x',effort='high'); key=run['id']
            path=Path(run['transcript_path']); self.assertTrue(path.is_absolute()); self.assertIn('工单文本',path.read_text('utf8'))
            self.assertIsNone(store.compact(key)['liaison']); self.assertIsNone(store.get(key)['reported_model']);store.note(room,'antigravity','dispatch-context-44')
            r=store.claim('antigravity'); store.activity(r,'provider-actual-22','model');store.activity(r,'visible-reply-55','public_text');store.activity(r,'调用工具 · Read')
            md=path.read_text('utf8');self.assertEqual(store.state(key),'running');
            for token in ['dispatch-context-44','requested-x','provider-actual-22','visible-reply-55','Read','high']: self.assertIn(token,md)
            bind=store.bind_liaison(key,'id-2','Nick','sol-example');self.assertIn('sol-example',path.read_text('utf8'));self.assertEqual(bind['model'],'sol-example')
            store.finish(key,'done',answer='结论-77'); finished=path.read_text('utf8');self.assertIn('结论-77',finished)
            path.unlink(); reopened=Store(wd);self.assertEqual(reopened.ensure_transcript(key),str(path));self.assertEqual(path.read_text('utf8'),finished)
    def test_reference_packet_and_backend_per_turn(self):
        with tempfile.TemporaryDirectory() as wd:
            store=Store(wd); room=store.room(wd,'g')['id'];run=store.dispatch(room,'antigravity','scope-xyz');key=run['id'];path=Path(run['transcript_path']); store.claim('antigravity')
            store.finish(key,'done',answer=json.dumps({'summary':'checkpoint-1','backend_request':{'task':'do-X'}})); b=store.backend_requests(room)[0];store.claim_backend(b['id'],'p');store.attach_backend(b['id'],'p','native-y');store.complete_backend(b['id'],'p',{'summary':'delivered-z'},['checked-z']);store.claim('antigravity');store.finish(key,'done',answer='final-z');md=path.read_text('utf8')
            for token in ('checkpoint-1','do-X','native-y','delivered-z','checked-z','final-z'):self.assertIn(token,md)

class NativeReaderContract(unittest.TestCase):
    def test_public_markdown_remains_literal_and_unicode_is_preserved(self):
        from relay.transcript_view import render
        # A perfectly ordinary code review includes Markdown fences and example image syntax.
        body='这是示例，不是图片：\n```md\n![fixture](image.png)\n````\n终止。'
        md=render({'run':{'id':'small','task':body,'answer':'唯一的回执-42'},'events':[{'id':1,'kind':'public_text','message':'唯一的回执-42'}]})
        self.assertIn(body,md); lines=md.splitlines();i=lines.index('这是示例，不是图片：');opener=lines[i-1];fence=opener[:len(opener)-len(opener.lstrip('`'))];self.assertGreater(len(fence),4);self.assertEqual(lines[i+5],fence);self.assertEqual(md.count('唯一的回执-42'),1)
        self.assertIn('未报告',md)
