"""Antigravity → Codex regression tests over MCP stdio, SQLite and a real JSONL subprocess."""
import asyncio
from contextlib import asynccontextmanager, closing
from datetime import timedelta
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

FIXTURE = Path(__file__).resolve().with_name('reverse_codex_fixture.py')
TERMINAL = {'done', 'failed', 'cancelled', 'blocked', 'interrupted'}


def option(argv, *names):
    for i, arg in enumerate(argv):
        name, eq, value = arg.partition('=')
        if name in names:
            return value if eq else argv[i + 1]
    return None


def acquire_worker_lock(path):
    with closing(sqlite3.connect(path, timeout=5)) as conn:
        conn.execute('BEGIN EXCLUSIVE')


class ReverseCodex(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='reverse codex test ')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.workspace = self.root / 'workspace with spaces'
        self.workspace.mkdir()

    @asynccontextmanager
    async def client(self, sandbox=None, *, ledger='ledger', roots=None):
        args = ['-B', '-u', str(FIXTURE), '--host', str(self.root), ledger]
        if sandbox:
            args.append(sandbox)
        params = StdioServerParameters(command=sys.executable, args=args, env={
            'PYTHONUTF8': '1', 'RELAY_CODEX_BIN': sys.executable, 'REVERSE_FIXTURE_DIR': str(self.root)})
        async def list_roots(_context):
            return types.ListRootsResult(roots=[types.Root(uri=path.as_uri()) for path in roots])

        async with stdio_client(params) as (rx, tx), ClientSession(
            rx, tx, read_timeout_seconds=timedelta(seconds=15),
            list_roots_callback=list_roots if roots is not None else None,
        ) as session:
            await session.initialize()
            try:
                yield session
            finally:
                # Release held CLIs even when an assertion fails, before MCP shutdown.
                for entered in self.root.glob('*.entered'):
                    entered.with_suffix('.release').touch()

    async def call(self, session, name, **args):
        result = await session.call_tool(name, args)
        self.assertFalse(result.isError, f'{name}: {result.content}')
        row = result.structuredContent if result.structuredContent is not None else json.loads(result.content[0].text)
        if name in ('codex_dispatch', 'codex_status', 'codex_cancel', 'codex_wait'):
            self.assertIsInstance(row['id'], str)
            self.assertTrue(row['id'])
            if 'run_id' in args:
                self.assertEqual(row['id'], args['run_id'])
        return row

    async def open_room(self, session):
        return (await self.call(session, 'codex_open_room', workspace=str(self.workspace),
                                goal='工程总目标', brief='room brief 5723'))['id']

    async def run_id(self, session, task, **kwargs):
        return (await self.call(session, 'codex_dispatch', task=task, **kwargs))['id']

    def report(self, tag):
        return json.loads((self.root / f'call-{tag}.json').read_text(encoding='utf-8'))

    async def status(self, session, key, wait=0):
        return await self.call(session, 'codex_status', run_id=key, wait_seconds=wait)

    async def finish(self, session, key, expected='done'):
        async with asyncio.timeout(15):
            while True:
                row = await self.status(session, key, 1)
                if row['state'] in TERMINAL:
                    self.assertEqual(row['state'], expected, row)
                    return row
                await asyncio.sleep(.05)

    async def entered(self, session, key, tag):
        async with asyncio.timeout(15):
            while not (self.root / (tag + '.entered')).exists():
                row = await self.status(session, key)
                self.assertNotIn(row['state'], TERMINAL, row)
                await asyncio.sleep(.05)

    async def test_legacy_dispatch_actual_cli_contract(self):
        task = 'inspect 审查 "quoted path" & report\nSTDIN-ONLY-85bc'
        async with self.client() as session:
            key = await self.run_id(session, task, model='fixture-model', effort='high')
            row = await self.call(session, 'codex_wait', run_id=key)
            self.assertEqual(row['state'], 'done', row)
        self.assertEqual(json.loads(row['answer'])['summary'], 'receipt/inspect')
        report = self.report('inspect')
        argv = report['argv']
        self.assertNotIn('STDIN-ONLY-85bc', ' '.join(argv))
        self.assertEqual(report['packet']['task'], task)
        self.assertFalse({'--yolo', '--dangerously-bypass-approvals-and-sandbox'} & set(argv))
        self.assertEqual(option(argv, '--sandbox', '-s'), 'read-only')
        self.assertEqual(option(argv, '--model', '-m'), 'fixture-model')
        self.assertIn('model_reasoning_effort=high', [s.replace('"', '') for s in argv])
        cwd = Path(report['cwd']).resolve()
        self.assertEqual(cwd, self.workspace)
        self.assertEqual((cwd / (option(argv, '--cd', '-C') or '.')).resolve(), self.workspace)

    async def test_host_workspace_beats_installation_fallback(self):
        current = self.root / 'actual chat project'
        current.mkdir()
        roots = [current]
        async with self.client(roots=roots) as session:
            key = await self.run_id(session, 'host-root')
            await self.finish(session, key)
            self.assertEqual(Path(self.report('host-root')['cwd']), current)
            denied = await session.call_tool('codex_dispatch', {'task': 'forbidden', 'sandbox_mode': 'workspace-write'})
            self.assertTrue(denied.isError, denied)
            roots.append(self.workspace)
            ambiguous = await session.call_tool('codex_open_room', {'goal': 'ambiguous'})
            self.assertTrue(ambiguous.isError, ambiguous)
            room = await self.call(session, 'codex_open_room', workspace=str(current), goal='explicit')
            self.assertEqual(Path(room['workspace']), current)

    async def test_writes_require_both_host_and_run_opt_in(self):
        async with self.client(sandbox='workspace-write') as session:
            room = await self.open_room(session)
            view = await self.run_id(session, 'inspect-only', room_id=room)
            await self.finish(session, view)
            self.assertEqual(option(self.report('inspect-only')['argv'], '--sandbox', '-s'), 'read-only')
            key = await self.run_id(session, 'edit', room_id=room, sandbox_mode='workspace-write')
            row = await self.finish(session, key)
            self.assertEqual(json.loads(row['answer'])['changed_files'], ['from-fixture.txt'])
        self.assertEqual((self.workspace / 'from-fixture.txt').read_text(encoding='utf-8'), 'workspace opt-in')
        report = self.report('edit')
        self.assertEqual(option(report['argv'], '--sandbox', '-s'), 'workspace-write')
        self.assertEqual(Path(report['cwd']), self.workspace)

    async def test_receipt_and_room_lookup_after_host_restart(self):
        async with self.client() as session:
            room = await self.open_room(session)
            key = await self.run_id(session, 'persist', room_id=room)
            answer = (await self.finish(session, key))['answer']
            self.assertEqual(json.loads(answer)['summary'], 'receipt/persist')
        async with self.client() as restarted:
            rooms = await self.call(restarted, 'codex_rooms')
            self.assertIn(room, [r['id'] for r in rooms['rooms']])
            board = await self.call(restarted, 'codex_room_status', room_id=room)
            self.assertEqual([(r['id'], r['state']) for r in board['runs']], [(key, 'done')])
            self.assertEqual((await self.finish(restarted, key))['answer'], answer)
        # Same workspace and executable, different ledger: no global/default database fallback.
        async with self.client(ledger='empty-ledger') as fresh:
            rooms = await self.call(fresh, 'codex_rooms')
            self.assertNotIn(room, [r['id'] for r in rooms['rooms']])
            unknown = await fresh.call_tool('codex_status', {'run_id': key, 'wait_seconds': 0})
            self.assertTrue(unknown.isError, unknown)

    async def test_parallel_workers_forward_only_selected_receipt_and_feedback(self):
        async with self.client() as session:
            room = await self.open_room(session)
            a = await self.run_id(session, 'hold-alpha', room_id=room)
            b = await self.run_id(session, 'hold-beta', room_id=room)
            await asyncio.gather(self.entered(session, a, 'hold-alpha'), self.entered(session, b, 'hold-beta'))
            note = 'retell only to the successor 7109'
            fb = await self.call(session, 'codex_feedback', run_id=a, body=note)
            scope = {'scope': ['lib/'], 'acceptance': ['verify Unicode 甲']}
            child = await self.run_id(session, 'review', room_id=room, after=[a], refs=['lib/a.py'],
                                      assignment=scope, feedback_ids=[fb['feedback_id']])
            (self.root / 'hold-beta.release').touch()
            await self.finish(session, b)
            self.assertEqual((await self.status(session, child))['state'], 'queued')
            self.assertFalse((self.root / 'call-review.json').exists())
            (self.root / 'hold-alpha.release').touch()
            await self.finish(session, a)
            row = await self.finish(session, child)
            packet = self.report('review')['packet']
            self.assertEqual((packet['goal'], packet['brief']), ('工程总目标', 'room brief 5723'))
            self.assertEqual((packet['refs'], packet['assignment']), (['lib/a.py'], scope))
            parent, = packet['upstream']
            self.assertEqual((parent['id'], parent['handoff']['summary'], parent['handoff']['checks']),
                             (a, 'receipt/hold-alpha', ['check/hold-alpha']))
            self.assertEqual(packet['feedback'], [{'feedback_id': fb['feedback_id'], 'body': note}])
            response, = row['feedback']
            self.assertEqual((response['feedback_id'], response['state'], response['response']),
                             (fb['feedback_id'], 'responded', 'verified/review'))

    async def test_gemini_help_resumes_original_codex_job_once(self):
        async with self.client() as session:
            room = await self.open_room(session)
            key = await self.run_id(session, 'ask-parent', room_id=room)
            # No one can supply the receipt until wait returns; a terminal-only wait deadlocks here.
            waiting = await self.call(session, 'codex_wait', run_id=key)
            self.assertEqual(waiting['state'], 'waiting_backend', waiting)
            self.assertIsNone(waiting['handoff'])
            ticket, = waiting['backend_requests']
            self.assertEqual((ticket['run_id'], ticket['turn'], ticket['state']), (key, 1, 'pending'))
            request = dict(request_id=ticket['id'], owner='gemini-parent')
            claim = await self.call(session, 'codex_claim_help', **request)
            self.assertTrue(claim['claimed_now'])
            self.assertIn(ticket['spec']['task'], claim['prompt'])
            worker = 'gemini-helper-42'
            assigned = await self.call(session, 'codex_attach_help', **request, worker_id=worker)
            self.assertEqual((assigned['state'], assigned['worker_id']), ('assigned', worker))
            receipt = dict(summary='青色/' + key, checks=['compared labels'], changed_files=[], remaining=[])
            verification = ['Gemini parent independently verified the label']
            completion = dict(**request, receipt=receipt, verification=verification)
            resolved = await self.call(session, 'codex_complete_help', **completion)
            self.assertEqual((resolved['id'], resolved['state']), (ticket['id'], 'resolved'))
            final = await self.call(session, 'codex_wait', run_id=key)
            self.assertEqual(final['state'], 'done', final)
            self.assertEqual(json.loads(final['answer'])['summary'], 'final label: ' + receipt['summary'])

        # Replay a lost completion response after reconnect, when the original job is already done.
        async with self.client() as restarted:
            retry = await self.call(restarted, 'codex_complete_help', **completion)
            self.assertEqual((retry['id'], retry['run_id'], retry['state'], retry['receipt']),
                             (ticket['id'], key, 'resolved', {**receipt, 'verification': verification}))
            same = await self.status(restarted, key)
            self.assertEqual((same['state'], same['answer']), ('done', final['answer']))
            board = await self.call(restarted, 'codex_room_status', room_id=room)
            self.assertEqual([r['id'] for r in board['runs']], [key])
            events = [e['kind'] for e in board['events'] if e['run'] == key]
            self.assertEqual((events.count('backend_resolved'), events.count('running')), (1, 2))
        first, second = (self.report(f'ask-parent-{turn}')['packet'] for turn in (1, 2))
        self.assertEqual((first['run_id'], second['run_id']), (key, key))
        history, = second['backend_history']
        self.assertEqual((history['request_id'], history['worker_id']), (ticket['id'], worker))
        self.assertEqual(history['checkpoint']['summary'], 'draft ready; waiting for a label')
        self.assertEqual(history['receipt'], {**receipt, 'verification': verification})

    async def test_antigravity_advertises_progress_aux_pane(self):
        async with self.client() as session:
            tools = (await session.list_tools()).tools
            panel, = [t for t in tools if t.name == 'open_progress_panel']
            entries = panel.meta['com.google.antigravity/ui']['entrypoints']
            entry_types = {e['type'] for e in entries}
            self.assertEqual(entry_types, {'aux_pane', 'global'})
            names = {t.name for t in tools}
            self.assertTrue({'codex_park', 'panel_claim_wake', 'panel_report_wake'} <= names, names)
            resource, = (await session.read_resource(panel.meta['ui']['resourceUri'])).contents
            self.assertIn('panel_snapshot', resource.text)
            self.assertIn('panel_claim_wake', resource.text)
            self.assertIn('ui/message', resource.text)
            self.assertIn('room-select', resource.text)
            self.assertIn('bind-wake-btn', resource.text)

    async def test_panel_wake_handoff_claim_and_ack(self):
        async with self.client() as session:
            room = await self.open_room(session)
            first = await self.call(session, 'codex_dispatch', task='hold-wake-a SECRET-WAKE-TOKEN',
                                    room_id=room, wake_on_attention=True)
            second = await self.call(session, 'codex_dispatch', task='hold-wake-b',
                                     room_id=room, wake_on_attention=True)
            self.assertEqual(first['wake']['transport'], 'progress_panel')
            a, b = first['id'], second['id']
            await asyncio.gather(self.entered(session, a, 'hold-wake-a'), self.entered(session, b, 'hold-wake-b'))
            self.assertEqual((await self.call(session, 'codex_park', run_id=a))['disposition'], 'parked')
            self.assertEqual((await self.call(session, 'codex_park', run_id=b))['disposition'], 'parked')
            snap_before = await self.call(session, 'panel_snapshot', room_id=room)
            self.assertFalse(snap_before['wake_pending'])

            (self.root / 'hold-wake-a.release').touch()
            async with asyncio.timeout(10):
                while True:
                    snap = await self.call(session, 'panel_snapshot', room_id=room)
                    if snap['wake_pending']:
                        break
                    await asyncio.sleep(.05)

            # Re-opening the panel with {} shows the global overview without auto-claiming wakes globally.
            reopened = await self.call(session, 'open_progress_panel')
            self.assertEqual((reopened['scope'], reopened['bound'], reopened['wake_pending']), ('all', False, False))
            room_entry, = [r for r in reopened['rooms'] if r['id'] == room]
            self.assertTrue(room_entry['wake_pending'])
            self.assertIn(a, [r['id'] for r in reopened['runs']])

            claimed = await self.call(session, 'panel_claim_wake', room_id=room)
            self.assertTrue(claimed['pending'])
            self.assertEqual((claimed['run_id'], claimed['kind']), (a, 'done'))
            self.assertIn(f'codex_status(run_id="{a}", wake_event={claimed["event"]})', claimed['message'])
            self.assertNotIn('SECRET-WAKE-TOKEN', claimed['message'])
            # Atomic single claim: a second claim sees nothing pending.
            self.assertFalse((await self.call(session, 'panel_claim_wake', room_id=room))['pending'])

            reported = await self.call(session, 'panel_report_wake', room_id=room,
                                       event=claimed['event'], status='queued_unconfirmed')
            self.assertTrue(reported['updated'])

            acked = await self.call(session, 'codex_status', run_id=a, wake_event=claimed['event'])
            self.assertEqual(acked['wake']['status'], 'acknowledged')
            self.assertEqual(acked.get('also_check'), [b])

            (self.root / 'hold-wake-b.release').touch()
            await self.finish(session, b)
            # Foreground completion before re-park is ready and never creates a pending panel wake.
            self.assertEqual((await self.call(session, 'codex_park', run_id=b))['disposition'], 'ready')
            self.assertFalse((await self.call(session, 'panel_snapshot', room_id=room))['wake_pending'])

    async def test_progress_before_exit_and_cancel_releases_worker(self):
        async with self.client() as session:
            room = await self.open_room(session)
            key = await self.run_id(session, 'hold-progress', room_id=room)
            await self.entered(session, key, 'hold-progress')
            async with asyncio.timeout(10):
                while True:
                    board = await self.call(session, 'codex_room_status', room_id=room)
                    if any(e['run'] == key and 'inspect checkpoint hold-progress' in e['message']
                           for e in board['events']):
                        break
                    await asyncio.sleep(.05)
            running = await self.status(session, key)
            self.assertEqual(running['state'], 'running')
            self.assertIn('inspect checkpoint hold-progress',
                          Path(running['transcript_path']).read_text(encoding='utf-8'))
            await self.call(session, 'codex_cancel', run_id=key)
            await self.finish(session, key, 'cancelled')
            await asyncio.to_thread(acquire_worker_lock, self.root / 'hold-progress.lock')

    async def test_failed_parent_blocks_child_without_launching_it(self):
        async with self.client() as session:
            room = await self.open_room(session)
            parent = await self.run_id(session, 'fail', room_id=room)
            child = await self.run_id(session, 'never', room_id=room, after=[parent])
            row = await self.finish(session, parent, 'failed')
            self.assertTrue(row['error'].strip(), row)
            self.assertEqual(self.report('fail')['packet']['run_id'], parent)
            await self.finish(session, child, 'blocked')
            self.assertFalse((self.root / 'call-never.json').exists())


if __name__ == '__main__':
    unittest.main()
