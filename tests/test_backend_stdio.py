"""Verify receipt routing and restart recovery over MCP stdio, using local provider fixtures."""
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


@asynccontextmanager
async def client(wd):
    params = StdioServerParameters(command=sys.executable,
        args=['-B', '-u', str(ROOT / 'server.py'), '--demo', '--data-dir', wd], env={'PYTHONUTF8': '1'})
    async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as session:
        await session.initialize()

        async def call(name, **args):
            result = await session.call_tool(name, args)
            if result.isError:
                raise AssertionError(f'{name}: {result.content}')
            return result.structuredContent if result.structuredContent is not None else json.loads(result.content[0].text)

        yield call


async def room_runs(call, room):
    status = await call('room_status', room_id=room)
    return {row['id']: row for row in status['runs']}


class ProtocolReturn(unittest.IsolatedAsyncioTestCase):
    async def test_restart_at_waiting_claimed_assigned_and_return(self):
        with tempfile.TemporaryDirectory() as wd:
            async with client(wd) as call:
                room = (await call('open_room', workspace=wd, goal='接力验收'))['id']
                key = (await call('dispatch', room_id=room, agent='antigravity', task='[demo:backend] 验收阶段',
                                  assignment={'scope': ['service/'], 'acceptance': ['读回阶段']}))['id']
                child = (await call('dispatch', room_id=room, agent='claude', task='复核', after=[key]))['id']
                waiting = await asyncio.wait_for(call('read_run', run_id=key, wait_seconds=25), timeout=12)
                self.assertEqual(waiting['state'], 'waiting_backend')
                self.assertIsNone(waiting['handoff'])
                ticket, = waiting['backend_requests']
                req = ticket['id']
                self.assertNotIn('raw_answer', ticket)
                open_ticket, = (await call('backend_requests', room_id=room))['requests']
                self.assertEqual((open_ticket['id'], open_ticket['run_id'], open_ticket['state'], open_ticket['worker_id']),
                                 (req, key, 'pending', None))
                rows = await room_runs(call, room)
                self.assertEqual((rows[key]['state'], rows[child]['state'], rows[child]['waitingFor']),
                                 ('waiting_backend', 'queued', [key]))
            async with client(wd) as call:
                claim = await call('claim_backend', request_id=req, owner='demo-parent')
                self.assertTrue(claim['claimed_now'])
                self.assertIn(ticket['spec']['task'], claim['prompt'])
            async with client(wd) as call:
                self.assertFalse((await call('claim_backend', request_id=req, owner='demo-parent'))['claimed_now'])
                await call('attach_backend', request_id=req, owner='demo-parent', worker_id='simulated-native-worker')
                assigned, = (await call('read_run', run_id=key))['backend_requests']
                self.assertEqual((assigned['id'], assigned['state'], assigned['worker_id']),
                                 (req, 'assigned', 'simulated-native-worker'))
                self.assertEqual((await room_runs(call, room))[key]['backend']['id'], req)
            async with client(wd) as call:
                args = dict(request_id=req, owner='demo-parent', receipt={'summary': '可用字段 stage', 'checks': ['fixture only']},
                            verification=['读回模拟数据'])
                await call('complete_backend', **args)
                await call('complete_backend', **args)  # Replay must not enqueue a second continuation.
                done = await call('read_run', run_id=key, wait_seconds=15, include_packet=True, include_answer=True)
                self.assertEqual((done['id'], done['state'], done['packet']['run_id'], done['packet']['turn']),
                                 (key, 'done', key, 2))
                self.assertIn('可用字段 stage', done['handoff']['summary'])
                entry, = done['packet']['backend_history']
                self.assertEqual((entry['request_id'], entry['receipt']['verification']), (req, ['读回模拟数据']))
                archived, = done['backend_requests']
                self.assertEqual((archived['id'], archived['state'], archived['input_packet']['turn']), (req, 'resolved', 1))
                self.assertIn('backend_request', archived['raw_answer'])
                downstream = await call('read_run', run_id=child, wait_seconds=15, include_packet=True)
                self.assertEqual(downstream['state'], 'done')
                upstream, = downstream['packet']['upstream']
                self.assertEqual((upstream['id'], upstream['handoff']), (key, done['handoff']))
                rows = await room_runs(call, room)
                self.assertEqual({k: r['state'] for k, r in rows.items()}, {key: 'done', child: 'done'})
                self.assertEqual(rows[key]['handoff'], done['handoff'])
                self.assertEqual((await call('backend_requests', room_id=room))['requests'], [])

    async def test_release_then_cancel_assigned_request(self):
        with tempfile.TemporaryDirectory() as wd:
            async with client(wd) as call:
                room = (await call('open_room', workspace=wd, goal='cancel fixture'))['id']
                key = (await call('dispatch', room_id=room, agent='antigravity', task='[demo:backend] cancel'))['id']
                waiting = await call('read_run', run_id=key, wait_seconds=15)
                ticket, = waiting['backend_requests']
                req = ticket['id']
                await call('claim_backend', request_id=req, owner='first')
                released = await call('release_backend_claim', request_id=req, owner='first')
                self.assertEqual((released['state'], released['owner']), ('pending', None))
                await call('claim_backend', request_id=req, owner='second')
                await call('attach_backend', request_id=req, owner='second', worker_id='fixture-worker')
                stopped = await call('cancel_run', run_id=key)
                self.assertEqual((stopped['state'], stopped['workers_to_stop']), ('cancelled', ['fixture-worker']))
            async with client(wd) as call:
                row = (await room_runs(call, room))[key]
                self.assertEqual((row['state'], row['backend'], row['backend_count']), ('cancelled', None, 1))
                self.assertEqual((await call('backend_requests', room_id=room))['requests'], [])
                archived, = (await call('backend_requests', room_id=room, include_closed=True))['requests']
                self.assertEqual((archived['id'], archived['state'], archived['worker_id']),
                                 (req, 'cancelled', 'fixture-worker'))

    async def test_two_waiting_runs_receive_only_their_own_receipts(self):
        with tempfile.TemporaryDirectory() as wd:
            async with client(wd) as call:
                room = (await call('open_room', workspace=wd, goal='两张独立的工单'))['id']
                a, b = [(await call('dispatch', room_id=room, agent='antigravity',
                                    task=f'[demo:backend] {tag}'))['id'] for tag in ('A', 'B')]
                waiting = await asyncio.gather(*(call('read_run', run_id=k, wait_seconds=15) for k in (a, b)))
                self.assertEqual({r['id']: r['state'] for r in waiting}, {a: 'waiting_backend', b: 'waiting_backend'})
                requests = (await call('backend_requests', room_id=room))['requests']
                self.assertCountEqual([r['run_id'] for r in requests], [a, b])
                tickets = {r['run_id']: r['id'] for r in requests}
                self.assertNotEqual(tickets[a], tickets[b])

                # B returns first: its receipt must not wake or be forwarded to A.
                for run in (b, a):
                    req = tickets[run]
                    summary = '交付给 ' + run
                    await call('claim_backend', request_id=req, owner='parent')
                    await call('attach_backend', request_id=req, owner='parent', worker_id='fixture-' + run)
                    await call('complete_backend', request_id=req, owner='parent', receipt={'summary': summary})
                    result = await call('read_run', run_id=run, wait_seconds=15, include_packet=True)
                    self.assertEqual((result['id'], result['state'], result['packet']['turn']), (run, 'done', 2))
                    history, = result['packet']['backend_history']
                    self.assertEqual((history['request_id'], history['worker_id'], history['receipt']['summary']),
                                     (req, 'fixture-' + run, summary))
                    self.assertIn(summary, result['handoff']['summary'])
                    if run == b:
                        rows = await room_runs(call, room)
                        self.assertEqual((rows[a]['state'], rows[b]['state']), ('waiting_backend', 'done'))
                        pending, = (await call('backend_requests', room_id=room))['requests']
                        self.assertEqual((pending['id'], pending['state']), (tickets[a], 'pending'))
                self.assertEqual((await call('backend_requests', room_id=room))['requests'], [])
