import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from test_stdio import call
from test_artifact_handoff import ROOT


class Deadlines(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, service_flags, per_job, expected):
        with tempfile.TemporaryDirectory() as wd:
            fixture = ROOT / 'tests' / 'test_artifact_handoff.py'
            cfg = StdioServerParameters(command=sys.executable, args=['-B','-u',str(fixture),'fixture-server','--data-dir',wd,*service_flags],env={'PYTHONUTF8':'1'})
            async with stdio_client(cfg) as (rx,tx), ClientSession(rx,tx) as s:
                await s.initialize()
                room = (await call(s,'open_room',workspace=wd,goal='timeout test'))['id']
                async def job(options):
                    return (await call(s,'dispatch',room_id=room,agent='antigravity',task='write then hang',**options))['id']
                a = await job(per_job); b = await job({'timeout_seconds':1})
                done = await call(s,'read_run', run_id=b,wait_seconds=10,compact=True)
                self.assertEqual((done['state'],done['error_code']),('failed','timeout'))
                row = await call(s,'read_run',run_id=a,compact=True)
                self.assertEqual((row['state'],row['turn_timeout_seconds']),('running',expected))
                self.assertGreaterEqual(row['turn_elapsed_seconds'],1); self.assertIsNotNone(row['last_activity_at'])
                await call(s,'cancel_run',run_id=a)
                end = await call(s,'read_run',run_id=a,wait_seconds=7,compact=True)
                self.assertEqual(end['state'],'cancelled')

    async def test_unlimited_by_default(self):
        await self.exercise([],{},0)

    async def test_zero_overrides_service_deadline(self):
        await self.exercise(['--timeout','1'],{'timeout_seconds':0},0)

    async def test_cli_explicit_unlimited_and_positive_override(self):
        await self.exercise(['--timeout','0'],{'timeout_seconds':120},120)

class FormerCutoff(unittest.TestCase):
    def test_quiet_cli_can_finish_after_old_900_second_deadline(self):
        from unittest.mock import patch
        from relay.cli import invoke

        async def probe(wd):
            loop = asyncio.get_running_loop()
            original = loop.time
            shift = 0
            marker = Path(wd) / 'release'
            polls = 0
            def stop_reason():
                nonlocal shift, polls
                polls += 1
                if polls == 1:
                    shift = 901
                elif polls == 2:
                    marker.touch()
                return None
            script = "import time,json,pathlib\nwhile not pathlib.Path('release').exists(): time.sleep(.02)\nprint(json.dumps({'event':'result','result':{'status':'SUCCESS','response':'still here'}}))"
            with patch.object(loop, 'time', lambda: original() + shift), patch('relay.cli.invocation', return_value=([sys.executable, '-c', script],b'')):
                result = await invoke({'agent':'antigravity','packet':{'workspace':wd}}, lambda _:None, stop_reason)
                self.assertEqual(result['answer'], 'still here')
                self.assertGreaterEqual(polls, 2)
        with tempfile.TemporaryDirectory() as wd:
            asyncio.run(probe(wd))
