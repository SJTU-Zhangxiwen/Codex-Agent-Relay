"""Exercise artifact-led continuation and feedback routing across the actual stdio boundary."""
import hashlib
from pathlib import Path
import tempfile
import unittest
from test_stdio import call, client


class HandoffWire(unittest.IsolatedAsyncioTestCase):
    async def test_followup_without_success_dependency(self):
        with tempfile.TemporaryDirectory() as wd:
            path = Path(wd) / 'button.txt'
            path.write_bytes(b'click')
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            async with client(wd) as (s, _):
                room = (await call(s, 'open_room', workspace=wd, goal='验收接力'))['id']
                a = (await call(s, 'dispatch', room_id=room, agent='claude', task='第一棒'))['id']
                await call(s, 'read_run', run_id=a, wait_seconds=10)
                await call(s, 'record_artifact', run_id=a, path=path.name, checks=['读取内容等于 click'], remaining=['浏览器验收'], expected_sha256=digest)
                feedback = await call(s, 'post_feedback', run_id=a, body='请做按压反馈')
                b = (await call(s, 'dispatch', room_id=room, agent='antigravity', task='复核按钮', refs=[path.name], assignment={'context':digest}, feedback_ids=[feedback['id']]))['id']
                end = await call(s, 'read_run', run_id=b, wait_seconds=12, include_packet=True)
                self.assertEqual(end['state'], 'done'); self.assertEqual(end['parents'], [])
                self.assertIn('请做按压反馈', str(end['packet'])); self.assertIn(digest, str(end['packet']))
                self.assertIn(feedback['id'], str(end['feedback']))
            async with client(wd) as (s, _):
                detail = await call(s, 'read_run', run_id=a)
                compact = await call(s, 'read_run', run_id=a, compact=True)
                self.assertEqual(compact['artifact_count'], 1); self.assertNotIn('artifacts', compact)
                self.assertIn(digest, str(detail['artifacts']))
                self.assertIn('浏览器验收', Path(detail['transcript_path']).read_text('utf8'))
