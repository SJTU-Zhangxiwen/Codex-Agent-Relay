"""Offline acceptance: real scheduler processes, OS locks, SQLite, and CLI pipes."""
import json
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1]))
from relay import scheduler
from relay.contract import BRIEFING
from relay.store import Store

GEMINI = "antigravity"


def offline_cli(agent):
    """Echo the actual stdin packet; only the test driver can release this run."""
    raw = sys.stdin.buffer.read().decode("utf-8")
    if agent == GEMINI:
        raw = json.loads(raw)["message"]["content"]
    packet = json.loads(raw.removeprefix(BRIEFING))
    key, task = packet["run_id"], packet["task"]
    assert packet["agent"] == agent
    marker = f"{agent}/{key}/{task}"
    init = ({"event": "init", "model": marker} if agent == GEMINI else
            {"type": "system", "subtype": "init", "model": marker})
    print(json.dumps(init), flush=True)
    gate = Path(packet["workspace"]) / ("release-" + key)
    while not gate.exists():
        time.sleep(.025)
    answer = json.dumps({"summary": task, "evidence": [key]})
    result = ({"event": "result", "result": {"status": "SUCCESS", "conversation_id": key,
                                            "response": answer}} if agent == GEMINI else
              {"type": "result", "subtype": "success", "session_id": key, "result": answer})
    print(json.dumps(result), flush=True)


def serve(root, host, *limits):
    """Same entry points as the MCP host, without the transport or real model binaries."""
    root = Path(root)
    real_lock = scheduler.lane_lock

    @contextmanager
    def observed_lock(path):
        with real_lock(path) as acquired:
            # Observe *after* the OS verdict. Starting a process is not proof it competed.
            verdict = "held" if acquired else "busy"
            (root / host / verdict / path.name).touch()
            yield acquired

    def executable(agent):
        return [sys.executable, "-B", str(HERE), "--cli", agent]

    with patch.object(scheduler, "lane_lock", observed_lock), patch("relay.cli.executable", executable):
        runner = scheduler.Scheduler(Store(root / "ledger"), timeout=90, **dict(zip(("gemini_workers", "claude_workers"), map(int, limits))))
        try:
            runner.start()
            sys.stdin.buffer.read()  # Parent closes its pipe, including on assertion failure.
        finally:
            runner.close()


class ParallelScheduling(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="relay-parallel-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "ledger")
        self.room = self.store.room(str(self.root), "parallel acceptance")["id"]
        self.jobs = {}
        self.hosts = []

    def host(self, name, *limits):
        for verdict in ("held", "busy"):
            (self.root / name / verdict).mkdir(parents=True)
        proc = subprocess.Popen([sys.executable, "-B", str(HERE), "--host", str(self.root), name, *map(str, limits)],
                                stdin=subprocess.PIPE)
        self.hosts.append(proc)

        def close():
            proc.stdin.close()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                self.fail(f"scheduler {name} did not shut down")
            self.assertEqual(proc.returncode, 0, f"scheduler {name} exited abnormally")
        self.addCleanup(close)

    def submit(self, agent, task):
        key = self.store.dispatch(self.room, agent, task)["id"]
        self.jobs[key] = (agent, task)
        return key

    def until(self, label, predicate):
        deadline = time.monotonic() + 15
        while True:
            rows = {r["id"]: r for r in self.store.board(self.room)["runs"]}
            states = {k: r["state"] for k, r in rows.items()}
            for k, state in states.items():
                if state not in ("queued", "running", "done"):
                    self.fail(f"{label}: {k} is {state}: {self.store.get(k)['error']}")
            self.assertTrue(all(p.poll() is None for p in self.hosts), "scheduler exited")
            if predicate(rows):
                return
            if time.monotonic() >= deadline:
                self.fail(f"{label}: {[(self.jobs[k][1], s) for k, s in states.items()]}")
            time.sleep(.025)  # Poll durable signals; elapsed silence never counts as success.

    def entered(self, *keys):
        self.until("CLI start barrier", lambda rows: all(
            rows[k]["state"] == "running" and rows[k]["reported_model"] ==
            f"{self.jobs[k][0]}/{k}/{self.jobs[k][1]}" for k in keys))

    def contend(self):
        # Both providers have active CLIs on A. Discover the held lock names rather
        # than imposing a filename convention on the implementation.
        held = {p.name for p in (self.root / "A" / "held").iterdir()}
        self.assertGreaterEqual(len(held), 2)
        self.host("B")
        self.until("second scheduler attempted occupied provider locks", lambda _: all(
            (self.root / "B" / "busy" / name).exists() for name in held))

    def release(self, *keys):
        for k in keys:
            (self.root / ("release-" + k)).touch()

    def verify_receipts(self, capped=True):
        self.release(*self.jobs)
        self.until("final receipts", lambda rows: all(rows[k]["state"] == "done" for k in self.jobs))
        events = self.store.board(self.room)["events"]
        # Replay committed transitions, not snapshots: even a short over-claim counts.
        active = {GEMINI: set(), "claude": set()}
        for e in reversed(events):
            if e["kind"] not in ("running", "done"):
                continue
            k = e["run"]
            agent = self.jobs[k][0]
            if e["kind"] == "running":
                active[agent].add(k)
                if capped:
                    self.assertLessEqual(len(active[agent]), 4 if agent == GEMINI else 1,
                                     f"overlapping {agent} claims: {active[agent]}")
            else:
                active[agent].remove(k)
        for k, (agent, task) in self.jobs.items():
            with self.subTest(task=task):
                r = self.store.get(k)
                self.assertEqual((r["packet"]["run_id"], r["packet"]["task"]), (k, task))
                self.assertEqual(r["provider_id"], k)
                self.assertEqual((r["handoff"]["summary"], r["handoff"]["evidence"]), (task, [k]))
                own = [e for e in reversed(events) if e["run"] == k]
                self.assertEqual([e["kind"] for e in own if e["kind"] in ("running", "done")],
                                 ["running", "done"])
                self.assertEqual([e["message"] for e in own if e["kind"] == "model"],
                                 [f"{agent}/{k}/{task}"])

    def test_default_starts_six_gemini_and_two_claude_before_any_release(self):
        jobs = [self.submit(GEMINI, f"gemini-{i}") for i in range(6)]
        jobs.extend(self.submit("claude", f"claude-{i}") for i in range(2))
        self.host("A")
        self.entered(*jobs)
        self.contend()
        self.verify_receipts(capped=False)

    def test_four_gemini_then_fifth_takes_only_released_slot(self):
        first = [self.submit(GEMINI, f"gemini-{i}") for i in range(1, 5)]
        fifth = self.submit(GEMINI, "gemini-5")
        self.host("A", 4, 1)
        self.entered(*first)
        claude = self.submit("claude", "claude-at-capacity")
        self.entered(claude)  # Four held Gemini calls did not starve Claude.
        self.contend()
        self.assertEqual(self.store.state(fifth), "queued")
        self.entered(*first, claude)
        self.release(first[2])  # Deliberately out of FIFO completion order.
        self.entered(fifth, first[0], first[1], first[3], claude)
        self.assertEqual(self.store.state(first[2]), "done")
        self.verify_receipts()

    def test_claude_is_single_lane_across_hosts_and_independent_of_gemini(self):
        gemini = self.submit(GEMINI, "held-gemini")
        one = self.submit("claude", "claude-1")
        self.host("A", 4, 1)
        self.entered(gemini, one)
        two = self.submit("claude", "claude-2")
        self.contend()
        self.assertEqual(self.store.state(two), "queued")
        self.release(one)
        self.entered(gemini, two)  # Gemini never released its own slot.
        self.assertEqual(self.store.state(one), "done")
        self.verify_receipts()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--cli"]:
        offline_cli(sys.argv[2])
    elif sys.argv[1:2] == ["--host"]:
        serve(*sys.argv[2:])
    else:
        unittest.main()
