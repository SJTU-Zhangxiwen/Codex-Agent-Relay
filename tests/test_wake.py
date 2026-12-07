"""Offline wake contract: binding identifies the parent; parking requests one callback."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import Mock, patch

from mcp.shared.memory import create_connected_server_and_client_session as connect

from relay import wake
from relay.store import Store
from server import make_mcp


A = '12345678-1234-4234-abcd-123456789abc'
B = '23456789-2345-4345-bcde-23456789abcd'
PRIVATE = 'private-payload-not-for-the-parent-message'


class Board:
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / 'db')
        self.room = self.store.room(str(self.root), 'offline wake contract')['id']
        self.send = Mock(return_value='queued_unconfirmed')
        # Even if a future handler sends inline, no command may leave this process.
        self.enterContext(patch('subprocess.Popen', side_effect=AssertionError('unexpected subprocess')))

    def dispatch(self, thread=A, agent='claude', **kwargs):
        return self.store.dispatch(self.room, agent, PRIVATE, wake_thread=thread, **kwargs)['id']

    def park(self, run, disposition='parked', thread=A):
        self.assertEqual(wake.park(self.store, run, thread)['disposition'], disposition)

    def rows(self, sql, *args):
        with self.store.connection() as db:
            return [tuple(row) for row in db.execute(sql, args)]

    def event(self, run, kind):
        return self.rows('SELECT id FROM events WHERE run=? AND kind=? ORDER BY id DESC', run, kind)[0][0]

    def status(self, event):
        [(status,)] = self.rows('SELECT status FROM wake_events WHERE event=?', event)
        return status

    def drain(self):
        for _ in range(32):
            if not wake.deliver_one(self.store, self.send):
                return
        self.fail('outbox failed to become idle')

    def claim(self, run, agent='claude'):
        self.assertEqual(self.store.claim(agent)['id'], run)

    def backend(self, run):
        self.claim(run, 'antigravity')
        answer = json.dumps({'summary': PRIVATE, 'backend_request': {'task': PRIVATE}})
        self.store.finish(run, 'done', answer=answer)
        self.assertEqual(self.store.state(run), 'waiting_backend')
        return self.store.backend_requests(self.room)[0]['id']

    def resolve(self, request):
        self.store.claim_backend(request, A)
        self.store.attach_backend(request, A, 'fixture-child')
        self.store.complete_backend(request, A, {'summary': 'fixture receipt'})

    def assert_callback(self, run, kind, thread=A):
        (target, body), _ = self.send.call_args
        self.assertEqual(target, thread)
        self.assertIn(run, body)
        self.assertIn(kind, body)
        self.assertIn(f'wake_event={self.event(run, kind)}', body)
        self.assertNotIn(PRIVATE, body)


class WakeLedger(Board, unittest.TestCase):
    def test_foreground_completion_before_park_is_ready_and_never_sends(self):
        for state in ('done', 'failed', 'blocked', 'interrupted', 'cancelled'):
            with self.subTest(state=state):
                run = self.dispatch()
                self.claim(run)
                self.store.finish(run, state, answer=PRIVATE)
                self.drain()  # Also check the gap before the parent asks to park.
                self.send.assert_not_called()
                self.park(run, 'ready')
                self.drain()
                self.send.assert_not_called()

    def test_foreground_backend_request_is_ready_without_a_callback(self):
        run = self.dispatch(agent='antigravity')
        self.backend(run)
        self.park(run, 'ready')
        self.drain()
        self.send.assert_not_called()

    def test_park_before_completion_delivers_only_attention(self):
        for kind in ('done', 'failed', 'blocked', 'interrupted'):
            with self.subTest(kind=kind):
                run = self.dispatch()
                self.park(run)
                self.claim(run)
                self.store.note(self.room, 'all', PRIVATE)
                self.store.post_feedback(run, PRIVATE)
                for noise in ('activity', 'public_text', 'model', 'backend_claimed', 'backend_resolved'):
                    self.store.activity({'room': self.room, 'id': run}, PRIVATE, noise)
                self.drain()
                self.send.assert_not_called()
                self.store.finish(run, kind, answer=PRIVATE)
                self.drain()
                self.send.assert_called_once()
                self.assert_callback(run, kind)
                self.assertEqual(self.status(self.event(run, kind)), 'queued_unconfirmed')
                self.send.reset_mock()

    def test_unbound_or_cancelled_runs_do_not_send(self):
        unbound = self.dispatch(None)
        with self.assertRaises(ValueError):
            wake.park(self.store, unbound, A)
        self.claim(unbound)
        self.store.finish(unbound, 'done', answer=PRIVATE)
        cancelled = self.dispatch()
        self.park(cancelled)
        self.claim(cancelled)
        self.store.cancel(cancelled)
        self.store.finish(cancelled, 'done', answer=PRIVATE)
        self.drain()
        self.send.assert_not_called()

    def test_backend_rounds_need_a_fresh_park(self):
        run = self.dispatch(agent='antigravity')
        self.park(run)
        request = self.backend(run)
        self.drain()
        self.send.assert_called_once()
        self.assert_callback(run, 'backend_requested')
        first = self.event(run, 'backend_requested')
        self.resolve(request)
        request = self.backend(run)  # No re-park: the parent is in the foreground.
        self.drain()
        self.park(run, 'ready')
        self.send.assert_called_once()
        self.resolve(request)
        self.park(run)
        self.claim(run, 'antigravity')
        self.store.finish(run, 'done', answer=PRIVATE)
        self.drain()
        self.assertEqual(self.send.call_count, 2)
        self.assert_callback(run, 'done')
        # A delayed ACK for the first callback must not acknowledge the last one.
        wake.ack(self.store, run, first, A)
        self.assertEqual(self.status(first), 'acknowledged')
        self.assertEqual(self.status(self.event(run, 'done')), 'queued_unconfirmed')

    def test_released_claim_is_still_pending_attention(self):
        run = self.dispatch(agent='antigravity')
        self.park(run)
        req = self.backend(run)
        self.store.claim_backend(req, A)
        self.store.release_backend_claim(req, A)
        self.drain()
        self.assert_callback(run, 'backend_requested')

    def test_cancellation_in_progress_does_not_promise_a_wake(self):
        run = self.dispatch()
        self.claim(run)
        self.store.cancel(run)
        self.park(run, 'ready')
        self.store.finish(run, 'cancelled')
        self.drain()
        self.send.assert_not_called()

    def test_obsolete_backend_requests_are_not_sent(self):
        for action in ('cancel', 'resolve'):
            with self.subTest(action=action):
                run = self.dispatch(agent='antigravity')
                self.park(run)
                request = self.backend(run)
                if action == 'cancel':
                    self.store.cancel(run)
                else:
                    self.resolve(request)
                    self.claim(run, 'antigravity')
                self.drain()
                self.send.assert_not_called()
                with self.assertRaises(ValueError):
                    wake.ack(self.store, run, self.event(run, 'backend_requested'), A)

    def test_finish_and_outbox_rollback_together(self):
        run = self.dispatch()
        self.park(run)
        self.claim(run)
        real_event = self.store._event

        def abort_after_event(db, *args):
            real_event(db, *args)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM wake_events WHERE run=?', (run,)).fetchone()[0], 1)
            self.assertEqual(self.store.state(run), 'running')  # Independent reader.
            self.assertEqual(self.rows('SELECT event FROM wake_events'), [])
            raise RuntimeError('abort finish')

        with patch.object(self.store, '_event', side_effect=abort_after_event), self.assertRaisesRegex(RuntimeError, 'abort finish'):
            self.store.finish(run, 'done', answer=PRIVATE)
        self.assertEqual(self.store.state(run), 'running')
        self.assertEqual(self.rows("SELECT id FROM events WHERE run=? AND kind='done'", run), [])
        self.drain()
        self.send.assert_not_called()
        self.store.finish(run, 'done', answer=PRIVATE)
        self.drain()
        self.send.assert_called_once()

    def test_finish_racing_park_has_no_lost_or_extra_callback(self):
        # Either transaction can win. The disposition must match what actually ships.
        with ThreadPoolExecutor(2) as pool:
            for _ in range(4):
                run = self.dispatch()
                self.claim(run)
                start = Barrier(2)

                def race(fn, *args, **kwargs):
                    start.wait(10)
                    return fn(*args, **kwargs)

                park = pool.submit(race, wake.park, self.store, run, A)
                finish = pool.submit(race, self.store.finish, run, 'done', answer=PRIVATE)
                disposition = park.result(10)['disposition']
                finish.result(10)
                self.drain()
                self.assertIn(disposition, ('ready', 'parked'))
                self.assertEqual(self.send.call_count, int(disposition == 'parked'))
                if disposition == 'parked':
                    self.assert_callback(run, 'done')
                self.send.reset_mock()

    def test_duplicate_park_is_one_shot_even_if_second_round_completes_before_drain(self):
        run = self.dispatch(agent='antigravity')
        self.park(run)
        self.park(run)
        request = self.backend(run)
        self.resolve(request)
        self.claim(run, 'antigravity')
        self.store.finish(run, 'done', answer=PRIVATE)
        self.drain()
        self.send.assert_not_called()  # First event obsolete, second never armed.

    def test_delayed_old_backend_request_does_not_wake_for_new_request(self):
        run = self.dispatch(agent='antigravity')
        self.park(run)
        self.resolve(self.backend(run))
        old = self.event(run, 'backend_requested')
        self.park(run)
        self.backend(run)
        self.drain()
        self.send.assert_called_once()
        self.assert_callback(run, 'backend_requested')
        self.assertEqual(self.status(old), 'obsolete')

    def test_foreground_takeover_withdraws_pending_but_not_claimed_delivery(self):
        for pending in (True, False):
            with self.subTest(pending=pending):
                run = self.dispatch()
                self.park(run)
                self.claim(run)
                self.store.finish(run, 'done', answer=PRIVATE)
                event = self.event(run, 'done')
                if pending:
                    self.assertEqual(self.status(event), 'pending')
                    self.park(run, 'ready')
                    self.drain()
                    self.send.assert_not_called()
                    self.assertEqual(self.status(event), 'obsolete')
                else:
                    def take_over(target, message):
                        self.assertEqual(self.status(event), 'sending_unconfirmed')
                        self.park(run, 'ready')
                        return 'queued_unconfirmed'

                    self.send.side_effect = take_over
                    self.drain()
                    self.send.assert_called_once()
                    self.assertEqual(self.status(event), 'queued_unconfirmed')

    def test_one_callback_for_two_parked_jobs_in_same_chat(self):
        r, s = self.dispatch(), self.dispatch()
        for k in (r, s):
            self.park(k)
            self.claim(k)
            self.store.finish(k, 'done', answer=PRIVATE)
        self.drain()
        self.send.assert_called_once()
        self.assertEqual(wake.ack(self.store, r, self.event(r, 'done'), A), [s])

    def test_origin_foreground_read_reclaims_sibling_waits_only_in_its_chat(self):
        r, s, other = self.dispatch(), self.dispatch(), self.dispatch(B)
        self.park(r); self.park(s); self.park(other, thread=B)
        self.assertEqual(wake.foreground(self.store, r, B), [])
        self.assertEqual(set(wake.foreground(self.store, r, A)), {r,s})
        self.assertTrue(wake.info(self.store, other)['wake']['parked'])
        self.claim(r); self.store.finish(r, 'done', answer=PRIVATE)
        self.drain(); self.send.assert_not_called()

    def test_unavailable_cli_does_not_replay_or_accept_ack(self):
        run = self.dispatch()
        self.park(run)
        self.claim(run)
        self.store.finish(run, 'failed', error=PRIVATE)
        self.send.return_value = 'cli_unavailable'
        self.drain()
        self.store = Store(self.store.folder)
        self.drain()
        self.send.assert_called_once()
        event = self.event(run, 'failed')
        with self.assertRaises(ValueError):
            wake.ack(self.store, run, event, A)
        self.assertEqual(self.status(event), 'cli_unavailable')

    def test_dispatch_rollback_does_not_leave_a_binding(self):
        with self.assertRaises(ValueError):
            self.dispatch(feedback_ids=['missing-feedback'])
        self.assertEqual(self.rows('SELECT id FROM runs'), [])
        self.assertEqual(self.rows('SELECT run FROM wake_targets'), [])
        self.assertEqual(self.rows('SELECT run FROM events WHERE run IS NOT NULL'), [])

    def test_simultaneous_delivery_claim_and_early_ack(self):
        run = self.dispatch()
        self.park(run)
        self.claim(run)
        self.store.finish(run, 'done', answer=PRIVATE)
        event = self.event(run, 'done')
        count = 5
        start, entered, release = Barrier(count), Event(), Event()

        def hold_send(target, message):
            entered.set()
            if not release.wait(10):
                raise TimeoutError('test did not release fake sender')
            return 'queued_unconfirmed'

        self.send.side_effect = hold_send
        def race():
            start.wait(10)
            return wake.deliver_one(self.store, self.send)

        with ThreadPoolExecutor(count) as pool:
            futures = [pool.submit(race) for _ in range(count)]
            try:
                self.assertTrue(entered.wait(10))
                self.assertEqual(self.status(event), 'sending_unconfirmed')
                wake.ack(self.store, run, event, A)
            finally:
                release.set()
            for future in futures:
                future.result(10)
        self.drain()
        self.send.assert_called_once()
        self.assertEqual(self.status(event), 'acknowledged')

    def test_restart_preserves_park_pending_and_uncertain_claim(self):
        run = self.dispatch()
        self.park(run)
        self.store = Store(self.store.folder)
        self.claim(run)
        self.store.recover('claude')
        event = self.event(run, 'interrupted')
        self.store = Store(self.store.folder)
        self.send.side_effect = RuntimeError('lost sender after claim')
        with self.assertRaisesRegex(RuntimeError, 'lost sender'):
            wake.deliver_one(self.store, self.send)
        self.send.assert_called_once()
        self.assert_callback(run, 'interrupted')
        self.store = Store(self.store.folder)
        self.drain()
        self.send.assert_called_once()
        self.assertEqual(self.status(event), 'sending_unconfirmed')
        wake.ack(self.store, run, event, A)
        self.assertEqual(self.status(event), 'acknowledged')

    def test_ack_cannot_cross_run_event_or_thread(self):
        items = []
        for thread in (A, B):
            run = self.dispatch(thread)
            self.park(run, thread=thread)
            self.claim(run)
            self.store.finish(run, 'done', answer=PRIVATE)
            event = self.event(run, 'done')
            with self.assertRaises(ValueError):
                wake.ack(self.store, run, event, thread)  # Still pending.
            items.append((run, event, thread))
        self.send.return_value = 'delivery_unknown'
        self.drain()
        (r, e, _), (s, f, _) = items
        for bad in [(r, e, B), (s, e, B), (r, f, A), (r, e, None), (r, -1, A)]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wake.ack(self.store, *bad)
        self.assertEqual([self.status(x) for x in (e, f)], ['delivery_unknown'] * 2)
        wake.ack(self.store, r, e, A)
        wake.ack(self.store, r, e, A)
        self.assertEqual([self.status(x) for x in (e, f)], ['acknowledged', 'delivery_unknown'])
        self.store = Store(self.store.folder)
        self.drain()
        self.assertEqual(self.send.call_count, 2)


class WakeCLI(unittest.TestCase):
    def test_missing_cli_never_attempts_a_send(self):
        with patch.dict(os.environ, {'CODEX_APP_RUNTIME_CLI_PATH': ''}), patch.object(wake.shutil, 'which', return_value=None), patch.object(wake.subprocess, 'run') as cli:
            self.assertEqual(wake.codex_send(A, 'fixture'), 'cli_unavailable')
            cli.assert_not_called()

    def test_queue_arguments_and_uncertain_failures(self):
        exe, message = str(Path(sys.executable).resolve()), 'one argument "even with quotes"'
        cases = [(subprocess.CompletedProcess([], 0, stderr=b'resume warning'), 'queued_unconfirmed'),
                 (subprocess.CompletedProcess([], 0, stderr=b'Warning: message was queued, but could not resume thread ...'), 'queued_resume_failed'),
                 (subprocess.CompletedProcess([], 1), 'delivery_unknown'),
                 (subprocess.TimeoutExpired('fake', 45), 'delivery_unknown'),
                 (OSError('cannot start'), 'cli_unavailable')]
        for outcome, expected in cases:
            with self.subTest(expected=expected, outcome=outcome), patch.dict(os.environ, {'CODEX_APP_RUNTIME_CLI_PATH': exe}), patch.object(wake.subprocess, 'run') as cli:
                if isinstance(outcome, Exception):
                    cli.side_effect = outcome
                else:
                    cli.return_value = outcome
                self.assertEqual(wake.codex_send(A, message), expected)
                cli.assert_called_once()
                self.assertEqual(cli.call_args.args, ([exe, 'queue', '--thread', A, '--message', message, '--resume'],))
                self.assertGreater(cli.call_args.kwargs['timeout'], 0)
                self.assertFalse(cli.call_args.kwargs.get('shell', False))


class WakeMCP(Board, unittest.IsolatedAsyncioTestCase):
    def args(self, **extra):
        return dict(room_id=self.room, agent='claude', task=PRIVATE, **extra)

    async def test_public_tool_schemas(self):
        async with connect(make_mcp(self.store)) as session:
            tools = {t.name: t.inputSchema for t in (await session.list_tools()).tools}
        dispatch, park, read = (tools[name] for name in ('dispatch', 'park_run', 'read_run'))
        self.assertEqual(park.get('required'), ['run_id'])
        self.assertEqual(set(park['properties']), {'run_id', 'parked'})
        self.assertEqual(park['properties']['parked']['type'], 'boolean')
        self.assertIs(park['properties']['parked']['default'], True)
        self.assertEqual(dispatch['properties']['wake_on_attention']['type'], 'boolean')
        self.assertIs(dispatch['properties']['wake_on_attention']['default'], False)
        self.assertNotIn('wake_on_attention', dispatch['required'])
        self.assertNotIn('wake_event', read['required'])
        self.assertIn('integer', str(read['properties']['wake_event']))
        for schema in (dispatch, park, read):
            self.assertFalse({'ctx', 'thread', 'thread_id', 'threadId', 'wake_thread', 'target_thread'} & schema['properties'].keys())

    async def test_no_origin_refuses_dispatch_even_with_a_spoofed_argument(self):
        async with connect(make_mcp(self.store)) as session:
            for meta in (None, {}, {'threadId': 'not-a-uuid'}, {'openai/session': A}, {'threadId': 123}):
                with self.subTest(meta=meta):
                    result = await session.call_tool('dispatch', self.args(wake_on_attention=True), meta=meta)
                    self.assertTrue(result.isError)
            spoof = await session.call_tool('dispatch', self.args(wake_on_attention=True, threadId=A))
            self.assertTrue(spoof.isError)
            self.assertEqual(self.rows('SELECT id FROM runs'), [])
            self.assertEqual(self.rows('SELECT run FROM wake_targets'), [])
            ordinary = await session.call_tool('dispatch', self.args())
            self.assertFalse(ordinary.isError)
            self.assertEqual(self.rows('SELECT run FROM wake_targets'), [])

    async def test_demo_refuses_even_with_valid_origin(self):
        async with connect(make_mcp(self.store, demo=True)) as session:
            result = await session.call_tool('dispatch', self.args(wake_on_attention=True), meta={'threadId': A})
            self.assertTrue(result.isError)
            self.assertEqual(self.rows('SELECT id FROM runs'), [])

    async def test_only_origin_can_park_and_ack_via_mcp(self):
        self.enterContext(patch.object(wake, "cli_path", return_value=sys.executable))
        async with connect(make_mcp(self.store)) as session:
            async def call(name, args, thread=A):
                return await session.call_tool(name, args, meta={'threadId': thread} if thread else None)

            bound = await call('dispatch', self.args(wake_on_attention=True), A.upper())
            self.assertFalse(bound.isError, bound.content)
            self.assertEqual(bound.structuredContent['wake']['status'], 'foreground')
            self.assertIs(bound.structuredContent['wake']['parked'], False)
            run = bound.structuredContent['id']
            for wrong in (B, None):
                self.assertTrue((await call('park_run', {'run_id': run}, wrong)).isError)
            parked = await call('park_run', {'run_id': run})
            self.assertFalse(parked.isError, parked.content)
            self.assertEqual(parked.structuredContent['disposition'], 'parked')
            takeover = await call('park_run', {'run_id': run, 'parked': False})
            self.assertFalse(takeover.isError, takeover.content)
            self.assertEqual(takeover.structuredContent['disposition'], 'foreground')
            parked = await call('park_run', {'run_id': run})
            self.assertFalse(parked.isError, parked.content)
            self.claim(run)
            self.store.finish(run, 'done', answer=PRIVATE)
            self.drain()
            self.send.assert_called_once()
            event = self.event(run, 'done')
            for compact in (False, True):
                read = await call('read_run', {'run_id': run, 'compact': compact})
                self.assertFalse(read.isError, read.content)
                self.assertEqual(read.structuredContent['wake']['status'], 'queued_unconfirmed')
            for wrong in (B, None):
                self.assertTrue((await call('read_run', {'run_id': run, 'wake_event': event}, wrong)).isError)
            self.assertEqual(self.status(event), 'queued_unconfirmed')
            ack = await call('read_run', {'run_id': run, 'wake_event': event})
            self.assertFalse(ack.isError, ack.content)
            self.assertEqual(self.status(event), 'acknowledged')
            ready = await call('park_run', {'run_id': run})
            self.assertFalse(ready.isError, ready.content)
            self.assertEqual(ready.structuredContent['disposition'], 'ready')
            self.drain()
            self.send.assert_called_once()
