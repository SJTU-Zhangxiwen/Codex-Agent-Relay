import json
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from relay.store import Store


class BoardBackendTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(folder.name)
        self.room = self.store.room(folder.name, "board tests")["id"]

    def rows(self, room=None):
        return {r["id"]: r for r in self.store.board(room or self.room)["runs"]}

    def pause(self, running, task):
        # Feed a test fixture to the store; no provider or worker process is involved.
        self.store.finish(running["id"], "done", turn=running["packet"]["turn"], answer=json.dumps({
            "summary": "unit-test checkpoint", "backend_request": {"task": task},
        }))
        return self.store.get(running["id"])["backend_requests"][-1]

    def request(self, task, room=None):
        run = self.store.dispatch(room or self.room, "antigravity", "backend fixture")
        running = self.store.claim("antigravity")
        self.assertEqual(running["id"], run["id"])
        return self.pause(running, task)

    def resolve(self, ticket, worker):
        key = ticket["id"]
        self.store.claim_backend(key, "parent")
        self.store.attach_backend(key, "parent", worker)
        return self.store.complete_backend(key, "parent", {"summary": ticket["spec"]["task"]}, ["verified"])

    def assert_open(self, ticket, state, owner=None, worker=None, count=1):
        row = self.rows()[ticket["run_id"]]
        self.assertEqual(row["state"], "waiting_backend")
        self.assertEqual(row["backend_count"], count)
        self.assertEqual(row["backend"], {
            "id": ticket["id"], "turn": ticket["turn"], "state": state, "task": ticket["spec"]["task"],
            "owner": owner, "worker_id": worker, "updated": ticket["updated"],
        })

    def test_claim_release_reassign_and_cancel(self):
        ticket = self.request("show the registered worker")
        key, run = ticket["id"], ticket["run_id"]
        self.assert_open(ticket, "pending")
        self.assert_open(self.store.claim_backend(key, "parent-a"), "claimed", "parent-a")
        self.assert_open(self.store.release_backend_claim(key, "parent-a"), "pending")
        self.assert_open(self.store.claim_backend(key, "parent-b"), "claimed", "parent-b")
        bound = self.store.attach_backend(key, "parent-b", "worker-thread-42")
        self.assert_open(bound, "assigned", "parent-b", "worker-thread-42")

        stopped = self.store.cancel(run)
        self.assertEqual(stopped["workers_to_stop"], ["worker-thread-42"])
        row = self.rows()[run]
        self.assertEqual((row["state"], row["backend"], row["backend_count"]), ("cancelled", None, 1))
        self.assertEqual(self.store.get(run)["backend_requests"][0]["state"], "cancelled")

    def test_two_resolutions_resume_the_same_run_and_preserve_history(self):
        first = self.request("first backend task")
        run = first["run_id"]
        resolved = self.resolve(first, "worker-one")
        row = self.rows()[run]
        self.assertEqual((row["state"], row["backend"], row["backend_count"]), ("queued", None, 1))
        resumed = self.store.claim("antigravity")
        self.assertEqual((resumed["id"], resumed["packet"]["turn"]), (run, 2))
        self.assertEqual(resumed["packet"]["backend_history"][0]["receipt"], resolved["receipt"])

        second = self.pause(resumed, "second backend task")
        self.assertEqual(second["turn"], 2)
        self.assert_open(second, "pending", count=2)
        self.resolve(second, "worker-two")
        resumed = self.store.claim("antigravity")
        self.assertEqual((resumed["id"], resumed["packet"]["turn"]), (run, 3))
        self.assertEqual([h["request_id"] for h in resumed["packet"]["backend_history"]], [first["id"], second["id"]])
        self.store.finish(run, "done", turn=3, answer="finished")
        row = self.rows()[run]
        self.assertEqual((row["state"], row["backend"], row["backend_count"]), ("done", None, 2))
        history = self.store.get(run, with_packets=True, with_answers=True)["backend_requests"]
        self.assertEqual([(h["id"], h["state"], h["input_packet"]["turn"]) for h in history],
                         [(first["id"], "resolved", 1), (second["id"], "resolved", 2)])
        self.assertEqual([json.loads(h["raw_answer"])["backend_request"]["task"] for h in history],
                         ["first backend task", "second backend task"])

    def test_room_isolation_plain_runs_and_waiting_for(self):
        other = self.store.room(str(self.store.folder), "another room")["id"]
        self.assertEqual(self.rows(other), {})
        first = self.request("first local request")
        foreign = self.request("another room's request", other)
        sibling = self.request("second local request")
        parent = self.store.dispatch(self.room, "claude", "ordinary parent")["id"]
        child = self.store.dispatch(self.room, "claude", "dependent", after=[parent, first["run_id"]])["id"]

        local = self.rows()
        self.assertEqual(set(local), {first["run_id"], sibling["run_id"], parent, child})
        for ticket in (first, sibling):
            row = local[ticket["run_id"]]
            self.assertEqual((row["backend"]["id"], row["backend_count"]), (ticket["id"], 1))
        for key in (parent, child):
            self.assertEqual((local[key]["backend"], local[key]["backend_count"]), (None, 0))
        self.assertEqual(local[child]["waitingFor"], [parent, first["run_id"]])
        remote = self.rows(other)
        self.assertEqual(set(remote), {foreign["run_id"]})
        self.assertEqual(remote[foreign["run_id"]]["backend"]["id"], foreign["id"])
        self.assertEqual(self.store.claim("claude")["id"], parent)
        self.store.finish(parent, "done", answer="ready")
        self.assertEqual(self.rows()[child]["waitingFor"], [first["run_id"]])
        self.assertEqual(self.store.get(parent)["backend_requests"], [])

    def test_query_count_does_not_grow_with_the_number_of_runs(self):
        self.request("one active ticket")
        connect = self.store.connection

        def board_reads():
            statements = []

            @contextmanager
            def traced(write=False):
                with connect(write) as db:
                    db.set_trace_callback(statements.append)
                    yield db

            with patch.object(self.store, "connection", traced):
                self.store.board(self.room)
            return [s for s in statements if s.lstrip().upper().startswith(("SELECT", "WITH"))]

        before = board_reads()
        self.request("a second active ticket")
        for i in range(24):
            self.store.dispatch(self.room, "claude", f"ordinary run {i}")
        after = board_reads()
        self.assertEqual(sum("backend_requests" in s.lower() for s in after), 1)
        self.assertEqual(len(before), len(after))

    def test_board_stays_on_one_snapshot_when_another_connection_cancels(self):
        ticket = self.request("concurrent close")
        run = ticket["run_id"]
        writer = Store(self.store.folder)
        read_one = self.store._one

        def cancel_after_room_read(db, table, key):
            value = read_one(db, table, key)
            if table == "rooms":
                writer.cancel(run)
            return value

        with patch.object(self.store, "_one", cancel_after_room_read):
            before = self.rows()[run]
        self.assertEqual((before["state"], before["backend"]["id"], before["backend_count"]),
                         ("waiting_backend", ticket["id"], 1))
        after = self.rows()[run]
        self.assertEqual((after["state"], after["backend"], after["backend_count"]), ("cancelled", None, 1))
