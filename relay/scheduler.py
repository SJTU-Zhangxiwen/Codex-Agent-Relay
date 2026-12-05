"""One OS-owned dispatcher per provider, with bounded concurrent CLI executions."""
from __future__ import annotations

import asyncio
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import contextlib
import logging
import os
import threading

from .cli import RunError, invoke
from .store import AGENTS

MAX_GEMINI_WORKERS = 4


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
    def __init__(self, store, *, demo=False, timeout=0, gemini_workers=MAX_GEMINI_WORKERS):
        if type(gemini_workers) is not int or not 1 <= gemini_workers <= MAX_GEMINI_WORKERS:
            raise ValueError("gemini_workers must be an integer from 1 to 4")
        self.capacity = {"antigravity": gemini_workers, "claude": 1}
        self.store, self.demo, self.timeout = store, demo, timeout
        self.stop = threading.Event()
        self.threads = []

    def start(self):
        for agent in AGENTS:
            t = threading.Thread(target=self._lane, args=(agent,), name="relay-"+agent, daemon=True)
            t.start()
            self.threads.append(t)

    def close(self):
        self.stop.set()
        for t in self.threads:
            t.join()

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
        with ThreadPoolExecutor(max_workers=capacity, thread_name_prefix="relay-worker-" + agent) as pool:
            while not self.stop.is_set():
                for future in tuple(active):
                    if future.done():
                        active.remove(future)
                        future.result()
                while len(active) < capacity and not self.stop.is_set():
                    run = self.store.claim(agent, default_timeout=self.timeout)
                    if run is None:
                        break
                    active.add(pool.submit(self._run, run))
                if active:
                    wait(active, timeout=.35, return_when=FIRST_COMPLETED)
                else:
                    self.stop.wait(.35)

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
