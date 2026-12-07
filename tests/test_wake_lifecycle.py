"""Scheduler lifecycle with real SQLite claims and lanes, but no external CLIs."""
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import UUID

from relay import scheduler, wake
from relay.store import Store


class WakeLifecycle(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(root / 'ledger')
        self.room = self.store.room(str(root), 'offline lifecycle')['id']
        self.cli = self.enterContext(patch.object(wake, 'cli_path', return_value=sys.executable))
        self.send = Mock(return_value='queued_unconfirmed')
        deliver = wake.deliver_one
        self.claim = self.enterContext(patch.object(wake, 'deliver_one', side_effect=lambda store: deliver(store, self.send)))
        self.enterContext(patch('subprocess.Popen', side_effect=AssertionError('unexpected subprocess')))

    def parked_run(self, target=1):
        thread = str(UUID(int=target))
        run = self.store.dispatch(self.room, 'claude', 'offline', wake_thread=thread)['id']
        wake.park(self.store, run, thread)
        return run

    def backlog(self, size):
        for i in range(size):
            # A callback may coalesce sibling runs in the same chat.
            run = self.parked_run(i + 1)
            self.assertEqual(self.store.claim('claude')['id'], run)
            self.store.finish(run, 'interrupted')

    def statuses(self):
        with self.store.connection() as db:
            return [row[0] for row in db.execute('SELECT status FROM wake_events ORDER BY event')]

    def start(self, **kwargs):
        runner = scheduler.Scheduler(self.store, **kwargs)
        self.addCleanup(runner.close)
        runner.start()
        return runner

    def test_cli_less_host_leaves_claim_for_capable_host(self):
        self.backlog(1)
        probed = threading.Event()
        self.cli.side_effect = lambda: probed.set()  # returns None
        first = self.start()
        self.assertTrue(probed.wait(5))
        first.close()
        self.claim.assert_not_called()
        self.assertEqual(self.statuses(), ['pending'])

        self.cli.side_effect = None
        sent = threading.Event()

        def send(*_):
            sent.set()
            return 'queued_unconfirmed'

        self.send.side_effect = send
        second = self.start()
        self.assertTrue(sent.wait(5), 'capable live dispatcher did not claim the pending event')
        second.close()
        self.assertEqual(self.statuses(), ['queued_unconfirmed'])
        self.send.assert_called_once()

    def test_worker_publishes_on_stop_then_all_lanes_join_before_delivery(self):
        run = self.parked_run()
        entered = threading.Event()
        runner = scheduler.Scheduler(self.store)
        self.addCleanup(runner.close)

        def worker(row):
            entered.set()
            runner.stop.wait()
            self.store.finish(row['id'], 'interrupted')

        observed = []

        def send(*_):
            observed.append([lane.name for lane in runner.threads if lane.is_alive()])
            return 'queued_unconfirmed'

        self.send.side_effect = send
        with patch.object(runner, '_run', side_effect=worker):
            runner.start()
            self.assertTrue(entered.wait(5))
            runner.close()
        self.assertEqual(self.store.state(run), 'interrupted')
        self.assertEqual(observed, [[]])
        self.assertEqual(self.statuses(), ['queued_unconfirmed'])

    def test_shutdown_cap_keeps_tail_pending_without_retrying_unknown_delivery(self):
        self.backlog(4)
        runner = scheduler.Scheduler(self.store)
        self.addCleanup(runner.close)
        self.cli.side_effect = lambda: sys.executable if runner.stop.is_set() else None
        self.send.return_value = 'delivery_unknown'
        with patch.object(scheduler, '_WAKE_DRAIN_LIMIT', 2):
            runner.start()
            runner.close()
            runner.close()
        self.assertEqual(self.statuses(), ['delivery_unknown'] * 2 + ['pending'] * 2)
        self.assertEqual(len(set(call.args[1] for call in self.send.call_args_list)), 2)
        self.assertEqual(self.send.call_count, 2)

    def test_cli_lost_during_drain_leaves_next_chat_pending(self):
        self.backlog(2)
        runner = scheduler.Scheduler(self.store)
        self.addCleanup(runner.close)
        self.cli.side_effect = lambda: sys.executable if runner.stop.is_set() and not self.send.called else None
        runner.start()
        runner.close()
        self.assertEqual(self.statuses(), ['queued_unconfirmed', 'pending'])
        self.send.assert_called_once()

    def test_close_returns_while_send_is_blocked_and_never_claims_the_next_event(self):
        self.backlog(2)
        entered, release, closed = (threading.Event() for _ in range(3))

        def send(*_):
            entered.set()
            release.wait()
            return 'queued_unconfirmed'

        self.send.side_effect = send
        runner = self.start()

        def close():
            runner.close()
            closed.set()

        closer = threading.Thread(target=close, daemon=True)
        try:
            self.assertTrue(entered.wait(5))
            with patch.object(scheduler, '_WAKE_DRAIN_SECONDS', .1):
                closer.start()
                self.assertTrue(closed.wait(5), 'close waited for the blocked sender')
            self.assertEqual(self.statuses(), ['sending_unconfirmed', 'pending'])
        finally:
            release.set()
            if closer.ident is not None:
                closer.join(5)
            runner.close()
            runner._callback.join(5)
        self.assertEqual(self.statuses(), ['queued_unconfirmed', 'pending'])
        self.send.assert_called_once()

    def test_demo_does_not_deliver_even_at_shutdown(self):
        self.backlog(1)
        self.start(demo=True).close()
        self.cli.assert_not_called()
        self.claim.assert_not_called()
        self.assertEqual(self.statuses(), ['pending'])
