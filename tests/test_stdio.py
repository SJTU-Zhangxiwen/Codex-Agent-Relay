"""Integration tests over MCP stdio. Provider processes are fixtures or deliberately missing."""
import asyncio
import json
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.live_smoke import EXPECTED_SURFACE, room_status_matches_read_run, stdio_surface


@asynccontextmanager
async def client(directory, *, demo=True):
    args = ['-B', '-u', str(ROOT / 'server.py'), '--data-dir', directory]
    if demo:
        args.append('--demo')
    missing = str(Path(directory) / 'nonexistent.exe')
    params = StdioServerParameters(command=sys.executable, args=args, env={
        'PYTHONUTF8': '1', 'RELAY_AGY_BIN': missing, 'RELAY_CLAUDE_BIN': missing,
    })
    async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as session:
        yield session, await session.initialize()


async def call(session, name, **args):
    result = await session.call_tool(name, args)
    if result.isError:
        raise AssertionError(f'{name}: {result.content}')
    return result.structuredContent if result.structuredContent is not None else json.loads(result.content[0].text)


class Protocol(unittest.IsolatedAsyncioTestCase):
    async def test_tool_and_resource_inventory(self):
        with tempfile.TemporaryDirectory() as wd:
            async with client(wd) as (session, init):
                surface = await stdio_surface(session, init)
            self.assertEqual(init.serverInfo.name, 'agent-relay')
            for key, expected in EXPECTED_SURFACE.items():
                with self.subTest(listing=key):
                    self.assertEqual(surface[key], expected)

    async def test_stdio_dispatch_review_and_restart(self):
        with tempfile.TemporaryDirectory(prefix='relay MCP 空间 ') as wd:
            async with client(wd) as (s, _):
                room = (await call(s, 'open_room', workspace=wd, goal='比较一个排序规则'))['id']
                a = (await call(s, 'dispatch', room_id=room, agent='claude', task='设计'))['id']
                await call(s, 'post_note', room_id=room, body='定向消息', recipient='antigravity')
                b = (await call(s, 'dispatch', room_id=room, agent='antigravity', task='复核', after=[a]))['id']
                liaison = await call(s, 'bind_liaison', run_id=b, native_id='fixture-liaison')
                detail = await call(s, 'read_run', run_id=b, wait_seconds=15, include_packet=True, include_answer=True)
                first = await call(s, 'read_run', run_id=a, include_packet=True)
                self.assertEqual((first['state'], detail['state']), ('done', 'done'))
                self.assertEqual(first['packet']['notes'], [])
                self.assertEqual([n['body'] for n in detail['packet']['notes']], ['定向消息'])
                self.assertEqual(detail['packet']['upstream'], [
                    {'id': a, 'agent': 'claude', 'task': first['task'], 'handoff': first['handoff']},
                ])
                self.assertIn(a, str(detail['handoff']['evidence']))
                self.assertIn('定向消息', detail['answer'])
                board = await call(s, 'room_status', room_id=room)
                self.assertEqual(detail['parents'], [a])
                self.assertTrue(room_status_matches_read_run(room, (a, b), board, (first, detail)))
                # The live smoke must detect a lost dependency even when both runs say 'done'.
                self.assertFalse(room_status_matches_read_run(room, (a, b), board, (first, dict(detail, parents=[]))))
                for row in board['runs']:
                    self.assertNotIn('packet', row)
                    self.assertNotIn('answer', row)
            async with client(wd) as (s, _):
                self.assertEqual((await call(s, 'list_rooms'))['rooms'][0]['id'], room)
                saved = await call(s, 'read_run', run_id=b)
                self.assertEqual((saved['state'], saved['handoff'], saved['liaison']),
                                 ('done', detail['handoff'], liaison))
                self.assertNotIn('packet', saved)
                self.assertNotIn('answer', saved)
                c = (await call(s, 'dispatch', room_id=room, agent='antigravity', task='可取消'))['id']
                await call(s, 'cancel_run', run_id=c)
                self.assertEqual((await call(s, 'read_run', run_id=c, wait_seconds=8))['state'], 'cancelled')

    async def test_live_missing_cli_never_falls_back_to_demo(self):
        with tempfile.TemporaryDirectory() as wd:
            async with client(wd, demo=False) as (s, _):
                health = await call(s, 'check_agents')
                self.assertEqual(health['mode'], 'live')
                self.assertFalse(health['antigravity']['installed'])
                room = (await call(s, 'open_room', workspace=wd, goal='missing CLI smoke test'))['id']
                run = (await call(s, 'dispatch', room_id=room, agent='antigravity', task='probe'))['id']
                result = await call(s, 'read_run', run_id=run, wait_seconds=8, include_answer=True)
                self.assertEqual((result['state'], result['error_code'], result['answer']), ('failed', 'not_installed', None))
            async with client(wd) as (s, _):
                self.assertEqual((await call(s, 'list_rooms'))['rooms'], [])

    async def test_both_workers_can_overlap(self):
        with tempfile.TemporaryDirectory() as wd:
            async with client(wd) as (s, _):
                room = (await call(s, 'open_room', workspace=wd, goal='独立任务'))['id']
                agents = ('claude', 'antigravity')
                tickets = await asyncio.gather(*(
                    call(s, 'dispatch', room_id=room, agent=agent, task='独立处理') for agent in agents
                ))
                rows = await asyncio.gather(*(
                    call(s, 'read_run', run_id=t['id'], wait_seconds=15) for t in tickets
                ))
                for agent, ticket, row in zip(agents, tickets, rows, strict=True):
                    self.assertEqual((row['id'], row['agent'], row['state'], row['parents']),
                                     (ticket['id'], agent, 'done', []))
                self.assertLess(max(r['started'] for r in rows), min(r['ended'] for r in rows),
                                'Both runs completed, but their execution intervals did not overlap.')


if __name__ == '__main__':
    unittest.main()
