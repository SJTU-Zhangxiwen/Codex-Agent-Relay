"""One OS-owned dispatcher per provider, with on-demand CLI workers."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import queue
import threading
import time

from . import wake
from .cli import RunError, invoke
from .store import AGENTS


_WAKE_DRAIN_LIMIT = 8
_WAKE_DRAIN_SECONDS = 2.0


@contextlib.contextmanager
def lane_lock(path):
    with path.open("a+b") as fp:
        if not fp.tell():
            fp.write(b"0")
            fp.flush()
        fp.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            yield False
        else:
            yield True  # Closing the file releases the OS lock, including after a crash.


class Scheduler:
    def __init__(self, store, *, demo=False, timeout=0, gemini_workers=0, claude_workers=0):
        self.capacity = {"antigravity": gemini_workers, "claude": claude_workers}
        if any(type(n) is not int or n < 0 for n in self.capacity.values()):
            raise ValueError("worker counts must be nonnegative integers (0 = unlimited)")
        self.store, self.demo, self.timeout = store, demo, timeout
        self.stop = threading.Event()
        self.threads = []  # Provider lanes, each responsible for joining its workers.
        self._callback = None
        self._lanes_joined = threading.Event()
        self._drain_until = 0.0

    def start(self):
        if not self.demo:
            self._callback = threading.Thread(target=self._callbacks, name="relay-callback", daemon=True)
            self._callback.start()
        for agent in AGENTS:
            t = threading.Thread(target=self._lane, args=(agent,), name="relay-"+agent, daemon=True)
            t.start()
            self.threads.append(t)

    def close(self):
        self.stop.set()
        for t in self.threads:
            t.join()
        if self._callback is not None:
            if not self._lanes_joined.is_set():
                self._drain_until = time.monotonic() + _WAKE_DRAIN_SECONDS
                self._lanes_joined.set()
            # A CLI call already in flight owns its claim. Do not wait for it
            # beyond the budget or launch a second sender to retry it.
            self._callback.join(max(0, self._drain_until - time.monotonic()))

    def _callbacks(self):
        while not self.stop.is_set():
            try:
                if wake.cli_path() and not self.stop.is_set() and wake.deliver_one(self.store):
                    continue
            except Exception:
                logging.exception("Relay callback delivery")
            self.stop.wait(1)

        # Workers can publish interrupted/failed events as they exit.
        self._lanes_joined.wait()
        try:
            for _ in range(_WAKE_DRAIN_LIMIT):
                if time.monotonic() >= self._drain_until or not wake.cli_path():
                    break
                if time.monotonic() >= self._drain_until or not wake.deliver_one(self.store):
                    break
        except Exception:
            logging.exception("Relay callback shutdown drain")

    def _lane(self, agent):
        while not self.stop.is_set():
            try:
                with lane_lock(self.store.folder / (agent+".lock")) as acquired:
                    if acquired:
                        self.store.recover(agent)
                        self._serve_pool(agent)
                    else:
                        self.stop.wait(.8)
            except Exception:
                logging.exception("%s scheduler loop", agent)
                self.stop.wait(1)

    def _serve_pool(self, agent):
        # Only the lock owner claims; it must join every worker before releasing the lock.
        # Never claim ahead of a free slot: queued runs remain cancellable and can still take feedback.
        capacity = self.capacity[agent]
        active = set()
        errors = queue.SimpleQueue()

        def execute(run):
            try:
                self._run(run)
            except Exception as exc:
                # A ledger failure outside normal CLI handling requires lane recovery.
                errors.put(exc)

        try:
            while not self.stop.is_set():
                active = {worker for worker in active if worker.is_alive()}
                if not errors.empty():
                    raise errors.get()
                if not capacity or len(active) < capacity:
                    run = self.store.claim(agent, default_timeout=self.timeout)
                    if run is not None:
                        worker = threading.Thread(target=execute, args=(run,),
                                                  name=f"relay-worker-{agent}-{run['id']}")
                        try:
                            worker.start()
                        except RuntimeError as exc:
                            self.store.finish(run["id"], "failed", turn=run["packet"]["turn"],
                                              error=str(exc), code="runner_error")
                            raise
                        active.add(worker)
                        continue
                self.stop.wait(.35)
        finally:
            for worker in active:
                worker.join()

    def _run(self, r):
        def stopped():
            if self.stop.is_set(): return "interrupted"
            if self.store.state(r["id"]) == "cancelling": return "cancelled"
            return None
        def record_drain():
            self.store.feedback_drained(r["id"], r["packet"]["turn"])

        try:
            result = asyncio.run(invoke(
                r, lambda msg: self.store.activity(r, msg), stopped,
                demo=self.demo, timeout=r["packet"]["turn_timeout_seconds"],
                publish=lambda kind,msg: self.store.activity(r, msg, kind),
                on_drain=record_drain if r["packet"].get("feedback") else None,
            ))
        except RunError as e:
            state = e.code if e.code in ("cancelled", "interrupted") else "failed"
            self.store.finish(r["id"], state, turn=r["packet"]["turn"], error=str(e), code=e.code)
        except Exception as e:
            self.store.finish(r["id"], "failed", turn=r["packet"]["turn"], error=f"{type(e).__name__}: {str(e)[:640]}", code="runner_error")
        else:
            self.store.finish(r["id"], "done", turn=r["packet"]["turn"], **result)
