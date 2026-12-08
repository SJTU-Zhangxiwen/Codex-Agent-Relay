"""Persistent task board and the context contract. All transitions and their events commit together."""
from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .artifacts import list_artifacts
from .tracking import Tracking, SCHEMA as TRACKING_SCHEMA
from . import wake
from . import contract
from .backend import BackendQueue, OPEN, SCHEMA as BACKEND_SCHEMA
from .contract import InvalidBackendRequest, dump, handoff, text

# AGENTS is the public forward MCP roster (including its doctor report).
AGENTS = ("claude", "antigravity")
PROVIDERS = (*AGENTS, "codex")
TERMINAL = {"done", "failed", "blocked", "cancelled", "interrupted"}
JSON_COLS = {"parents", "refs", "packet", "handoff"}


def record(row):
    return {k: json.loads(v) if k in JSON_COLS and v is not None else v for k, v in dict(row).items()}


SCHEMA = """
CREATE TABLE IF NOT EXISTS rooms(id TEXT PRIMARY KEY, goal TEXT NOT NULL, workspace TEXT NOT NULL, brief TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, room TEXT NOT NULL REFERENCES rooms(id), agent TEXT NOT NULL, task TEXT NOT NULL, parents TEXT NOT NULL, refs TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL, started REAL, ended REAL, packet TEXT, handoff TEXT, answer TEXT, error TEXT, error_code TEXT, provider_id TEXT);
CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY, room TEXT NOT NULL REFERENCES rooms(id), recipient TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, room TEXT NOT NULL REFERENCES rooms(id), run TEXT REFERENCES runs(id), kind TEXT NOT NULL, message TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS run_deadlines(run_id TEXT PRIMARY KEY REFERENCES runs(id), seconds INTEGER NOT NULL CHECK(seconds >= 0));
CREATE TABLE IF NOT EXISTS run_codex_sandboxes(run_id TEXT PRIMARY KEY REFERENCES runs(id), requested TEXT NOT NULL CHECK(requested IN ('read-only','workspace-write')));
CREATE TABLE IF NOT EXISTS run_models(run_id TEXT PRIMARY KEY REFERENCES runs(id), requested TEXT, effort TEXT, reported TEXT);
CREATE TABLE IF NOT EXISTS feedback_items(
 id TEXT PRIMARY KEY, origin_run_id TEXT NOT NULL REFERENCES runs(id), body TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS feedback_routes(
 feedback_id TEXT NOT NULL REFERENCES feedback_items(id), run_id TEXT NOT NULL REFERENCES runs(id),
 state TEXT NOT NULL, turn INTEGER, packed_at REAL, delivered_at REAL, responded_at REAL, response TEXT,
 forwarded_to_run_id TEXT REFERENCES runs(id), PRIMARY KEY(feedback_id,run_id));
CREATE INDEX IF NOT EXISTS feedback_by_run ON feedback_routes(run_id,state,turn);
CREATE UNIQUE INDEX IF NOT EXISTS feedback_owner ON feedback_routes(feedback_id) WHERE forwarded_to_run_id IS NULL;
CREATE INDEX IF NOT EXISTS run_events ON events(run,id);
CREATE INDEX IF NOT EXISTS queue_idx ON runs(agent,state,created);
CREATE INDEX IF NOT EXISTS room_runs ON runs(room,created);
CREATE TABLE IF NOT EXISTS panel_bindings(session TEXT PRIMARY KEY, room TEXT NOT NULL REFERENCES rooms(id));
CREATE INDEX IF NOT EXISTS room_events ON events(room,id);
CREATE INDEX IF NOT EXISTS room_notes ON notes(room,id);
"""


class Store(Tracking, BackendQueue):
    def __init__(self, folder, *, parent_label="Codex"):
        self.parent_label = parent_label
        self.folder = Path(folder).resolve()
        self.folder.mkdir(parents=True, exist_ok=True)
        self.path = self.folder / "relay.sqlite3"
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA + BACKEND_SCHEMA + TRACKING_SCHEMA + wake.SCHEMA)

    @contextmanager
    def connection(self, write=False):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
                start = db.execute('SELECT COALESCE(MAX(id),0) FROM events').fetchone()[0]
            yield db
            dirty = [x[0] for x in db.execute('SELECT DISTINCT run FROM events WHERE id>? AND run IS NOT NULL',(start,))] if write else []
            db.commit()
        finally:
            db.close()
        for key in dirty:
            # A failed view export must not replay an already committed dispatch. read_run repairs the file.
            try: self.ensure_transcript(key)
            except (OSError, sqlite3.OperationalError): logging.exception('Cannot publish transcript %s',key)

    @staticmethod
    def _one(db, table, key):
        # All callers supply a fixed table name, never tool input.
        row = db.execute(f"SELECT * FROM {table} WHERE id=?", (key,)).fetchone()
        if row is None:
            raise ValueError(f"找不到 {table}: {key}")
        return record(row)

    @staticmethod
    def _event(db, room, run, kind, message):
        db.execute("INSERT INTO events(room,run,kind,message,at) VALUES(?,?,?,?,?)", (room, run, kind, message, time.time()))

    def room(self, workspace, goal, brief="", *, panel_session=None):
        wd = Path(workspace).expanduser()
        if not wd.is_absolute() or not wd.is_dir():
            raise ValueError("workspace 必须是本机已存在的绝对目录")
        rid = "room_" + uuid.uuid4().hex[:12]
        with self.connection(True) as db:
            db.execute("INSERT INTO rooms VALUES(?,?,?,?,?)", (rid, text(goal,"goal"), str(wd.resolve()), brief, time.time()))
            if panel_session:
                db.execute("INSERT INTO panel_bindings VALUES (?,?) ON CONFLICT(session) DO UPDATE SET room=excluded.room", (panel_session, rid))
            self._event(db, rid, None, "room", f"{self.parent_label} 建立了任务室")
            return self._one(db, "rooms", rid)

    def rooms(self):
        with self.connection() as db:
            return [dict(r) for r in db.execute("SELECT * FROM rooms ORDER BY created DESC")]

    def dispatch(self, room, agent, task, after=(), refs=(), assignment=None, *, model=None, effort=None, feedback_ids=(), timeout_seconds=None, wake_thread=None, codex_sandbox=None):
        if timeout_seconds is not None and (type(timeout_seconds) is not int or timeout_seconds < 0):
            raise ValueError("timeout_seconds 必须是非负整数；0 表示不限时")
        if agent not in PROVIDERS:
            raise ValueError("未知的执行者：" + str(agent))
        if agent == "codex" and timeout_seconds:
            raise ValueError("Codex 工单不限时；timeout_seconds 只能为 0 或不传")
        if codex_sandbox is not None:
            if agent != "codex":
                raise ValueError("codex_sandbox is only for Codex runs")
            contract.checked_codex_sandbox(codex_sandbox)
        parents = list(dict.fromkeys(after))
        key = "run_" + uuid.uuid4().hex[:12]
        with self.connection(True) as db:
            self._one(db, "rooms", room)
            for p in parents:
                if self._one(db, "runs", p)["room"] != room:
                    raise ValueError("只能引用同一任务室里的运行")
            db.execute("INSERT INTO runs(id,room,agent,task,parents,refs,state,created) VALUES(?,?,?,?,?,?,?,?)", (key, room, agent, text(task,"task"), dump(parents), dump(list(refs)), "queued", time.time()))
            db.execute("INSERT INTO run_models(run_id,requested,effort) VALUES(?,?,?)",(key, text(model,"model") if model is not None else None,effort))
            if codex_sandbox is not None:
                db.execute("INSERT INTO run_codex_sandboxes VALUES(?,?)", (key, codex_sandbox))
            if wake_thread:
                db.execute("INSERT INTO wake_targets VALUES (?,?)",(key,wake_thread))
            if timeout_seconds is not None:
                db.execute("INSERT INTO run_deadlines VALUES(?,?)",(key,timeout_seconds))
            if fields := contract.assignment(assignment):
                db.execute("INSERT INTO run_assignments VALUES(?,?)", (key, dump(fields)))
            for fid in dict.fromkeys(feedback_ids or ()):
                self._forward_feedback(db, fid, key)
            self._event(db, room, key, "queued", "已派单 · " + agent)
        return {"id": key, "room": room, "agent": agent, "state": "queued", "parents": parents, "transcript_path":str(self._transcript_path(key)), "requested_model":model, "reasoning_effort":effort, "reported_model":None,"liaison":None}

    def note(self, room, recipient, body):
        if recipient not in (*PROVIDERS, "all"):
            raise ValueError("未知的留言对象：" + str(recipient))
        with self.connection(True) as db:
            self._one(db, "rooms", room)
            n = db.execute("INSERT INTO notes(room,recipient,body,created) VALUES(?,?,?,?)", (room, recipient, text(body,"body"), time.time())).lastrowid
            self._event(db, room, None, "note", f"{self.parent_label} → {recipient} · 留言 #{n}")
            return {"note_id": n, "recipient": recipient, "delivery": "next_matching_run_start"}

    # One immutable message, one row per destination. A forward never rewrites pipe/response evidence.
    _FEEDBACK_ROWS = """SELECT i.id,r.*,i.origin_run_id,i.body,i.created FROM feedback_routes r
                        JOIN feedback_items i ON i.id=r.feedback_id"""

    @classmethod
    def _feedback_for(cls, db, run_id):
        return [dict(row) for row in db.execute(cls._FEEDBACK_ROWS +
            ' WHERE r.run_id=? ORDER BY i.created,i.rowid', (run_id,))]

    @staticmethod
    def _feedback_counts(db, run_id):
        counts = dict.fromkeys(('pending','packed','delivered','responded','forwarded'), 0)
        counts.update(db.execute('SELECT state,count(*) FROM feedback_routes WHERE run_id=? GROUP BY state', (run_id,)))
        return {**counts, 'total':sum(counts.values())}

    def feedback_for(self, run_id):
        with self.connection() as db:
            self._one(db, 'runs', run_id)
            return self._feedback_for(db, run_id)

    def post_feedback(self, run_id, body):
        fid = 'fb_' + uuid.uuid4().hex
        with self.connection(True) as db:
            run = self._one(db, 'runs', run_id)
            db.execute('INSERT INTO feedback_items VALUES(?,?,?,?)', (fid, run_id, text(body,'body'), time.time()))
            db.execute("INSERT INTO feedback_routes(feedback_id,run_id,state) VALUES(?,?,'pending')", (fid,run_id))
            self._event(db, run['room'], run_id, 'feedback_posted', '登记定向反馈 · ' + fid)
            return dict(db.execute(self._FEEDBACK_ROWS+' WHERE r.feedback_id=?',(fid,)).fetchone())

    def forward_feedback(self, feedback_id, run_id):
        with self.connection(True) as db:
            return self._forward_feedback(db, feedback_id, run_id)

    def _forward_feedback(self, db, fid, run_id):
        target = self._one(db, 'runs', run_id)
        row = db.execute(self._FEEDBACK_ROWS + ' WHERE r.feedback_id=? AND r.forwarded_to_run_id IS NULL', (fid,)).fetchone()
        if row is None:
            raise ValueError(f'找不到反馈：{fid}')
        if row['run_id'] == run_id:
            return dict(row)  # Retrying the same route is harmless, even after claim.
        source = self._one(db, 'runs', row['run_id'])
        if source['room'] != target['room']:
            raise ValueError('反馈只能转交给同一任务室的工单')
        if target['state'] not in ('queued','waiting_backend'):
            raise ValueError('续单已启动或已结束；请在 dispatch 时传 feedback_ids')
        if row['state'] == 'responded':
            raise ValueError('反馈已有结构化回应')
        if (source['state'] in ('running','cancelling') and row['turn'] is not None
                and row['turn'] == source['packet']['turn']):
            raise ValueError('反馈已装入在途交接包，不能转交')
        if db.execute('SELECT 1 FROM feedback_routes WHERE feedback_id=? AND run_id=?',(fid,run_id)).fetchone():
            raise ValueError('不能将反馈转回已经转出它的工单')
        db.execute("UPDATE feedback_routes SET state='forwarded',forwarded_to_run_id=? WHERE feedback_id=? AND run_id=?",
                   (run_id, fid, source['id']))
        db.execute("INSERT INTO feedback_routes(feedback_id,run_id,state) VALUES(?,?,'pending')", (fid,run_id))
        self._event(db, source['room'], source['id'], 'feedback_forwarded', f'{fid} → {run_id}')
        self._event(db, target['room'], run_id, 'feedback_received', f"{fid} ← {source['id']}")
        return dict(db.execute(self._FEEDBACK_ROWS+' WHERE r.feedback_id=? AND r.run_id=?',(fid,run_id)).fetchone())

    @staticmethod
    def _pack_feedback(db, run_id, turn):
        db.execute("UPDATE feedback_routes SET state='packed',turn=?,packed_at=? WHERE run_id=? AND state='pending'",
                   (turn, time.time(), run_id))
        return [dict(row) for row in db.execute("""SELECT r.feedback_id,i.body FROM feedback_routes r
            JOIN feedback_items i ON i.id=r.feedback_id WHERE r.run_id=? AND r.turn=? AND r.state='packed'
            ORDER BY i.created,i.rowid""", (run_id,turn))]

    def feedback_drained(self, run_id, turn):
        with self.connection(True) as db:
            run = self._one(db, 'runs', run_id)
            if run['state'] not in ('running','cancelling') or run['packet']['turn'] != turn:
                return
            changed = db.execute("""UPDATE feedback_routes SET state='delivered', delivered_at=?
                WHERE run_id=? AND turn=? AND state='packed'""", (time.time(),run_id,turn)).rowcount
            if changed:
                self._event(db, run['room'], run_id, 'feedback_delivered', f'第 {turn} 轮 stdin 写入 {changed} 条反馈')

    def _record_feedback_responses(self, db, run, receipt):
        if 'feedback_responses' not in receipt:
            return
        accepted = []
        for item in receipt['feedback_responses']:
            changed = db.execute("""UPDATE feedback_routes SET state='responded', responded_at=?,response=?
                WHERE run_id=? AND turn=? AND feedback_id=? AND state='delivered'""",
                (time.time(),item['response'],run['id'],run['packet']['turn'],item['feedback_id'])).rowcount
            if changed:
                accepted.append(item)
                self._event(db, run['room'], run['id'], 'feedback_responded', '反馈已回应 · '+item['feedback_id'])
        receipt['feedback_responses'] = accepted

    def get(self, key, *, with_packets=False, with_answers=False):
        with self.connection() as db:
            db.execute('BEGIN')
            return self._detail(db,key,with_packets,with_answers)

    def _detail(self,db,key,with_packets,with_answers):
        r = self._one(db,'runs',key)
        row = db.execute('SELECT data FROM run_assignments WHERE run_id=?',(key,)).fetchone()
        r['artifacts'] = list_artifacts(db, key)
        r['feedback'] = self._feedback_for(db, key)
        r['assignment'] = json.loads(row[0]) if row else {}
        r['backend_requests'] = self._history(db,key,with_packets=with_packets,with_answers=with_answers)
        return {**r,**self._tracking(db,key)}

    def state(self, key):
        with self.connection() as db:
            r = db.execute("SELECT state FROM runs WHERE id=?", (key,)).fetchone()
            if r is None:
                raise ValueError(f"找不到运行: {key}")
            return r[0]

    @staticmethod
    def _board_backends(db, room):
        # Count all turns, but fetch details only for the latest still-open turn.
        open_states = ', '.join('?' for _ in OPEN)
        rows = db.execute(f"""
            WITH counts AS (
                SELECT b.run_id, COUNT(*) AS total,
                       MAX(CASE WHEN b.state IN ({open_states}) THEN b.turn END) AS open_turn
                FROM runs r JOIN backend_requests b ON b.run_id = r.id
                WHERE r.room = ?
                GROUP BY b.run_id
            )
            SELECT c.run_id, c.total, b.id, b.turn, b.state, b.spec, b.owner, b.worker_id, b.updated
            FROM counts c LEFT JOIN backend_requests b ON b.run_id = c.run_id AND b.turn = c.open_turn
        """, (*OPEN, room))
        by_run = {}
        for row in rows:
            backend = None
            if row["id"] is not None:
                backend = {k: row[k] for k in ("id", "turn", "state", "owner", "worker_id", "updated")}
                backend["task"] = json.loads(row["spec"]).get("task")
            by_run[row["run_id"]] = backend, row["total"]
        return by_run

    def board(self, room):
        with self.connection() as db:
            db.execute("BEGIN")
            info = self._one(db, "rooms", room)
            runs = [record(r) for r in db.execute("SELECT r.id,r.agent,r.task,r.parents,r.refs,r.state,r.created,r.started,r.ended,r.handoff,r.error,r.error_code,m.requested AS requested_model,m.reported AS reported_model,m.effort AS reasoning_effort,l.native_id,l.nickname,l.model AS liaison_model FROM runs r LEFT JOIN run_models m ON r.id=m.run_id LEFT JOIN run_liaisons l ON r.id=l.run_id WHERE r.room=? ORDER BY r.created", (room,))]
            # A dependency already finished is history, not something the agent is still waiting for.
            backends = self._board_backends(db, room)
            states = {r['id']: r['state'] for r in runs}
            for r in runs:
                native,nick,model=(r.pop(k) for k in ('native_id','nickname','liaison_model'))
                r['liaison'] = ({'native_id':native,'nickname':nick,'run_id':r['id'],**({'model':model} if model else {})} if native else None)
                r['transcript_path'] = str(self._transcript_path(r['id']))
                r["backend"], r["backend_count"] = backends.get(r["id"], (None, 0))
                r['waitingFor'] = [p for p in r['parents'] if states[p] != 'done'] if r['state'] == 'queued' else []
            events = [dict(e) for e in db.execute("SELECT id,run,kind,CASE WHEN kind='public_text' AND length(message)>240 THEN substr(message,1,240) || '… [见实录]' ELSE message END AS message,at FROM events WHERE room=? ORDER BY id DESC LIMIT 120", (room,))]
            notes = [dict(n) for n in db.execute("SELECT id,recipient,body,created FROM notes WHERE room=? ORDER BY id DESC LIMIT 24", (room,))]
            return {"room": info, "runs": runs, "events": events, "notes": notes}

    def claim(self, agent, *, default_timeout=0, codex_sandbox="read-only"):
        # Caller holds this provider's OS lane lock. Take notes AND upstream results at start, not at enqueue.
        with self.connection(True) as db:
            for row in db.execute("SELECT * FROM runs WHERE state='queued' AND agent=? ORDER BY created", (agent,)).fetchall():
                r = record(row)
                parents = [self._one(db, "runs", p) for p in r["parents"]]
                broken = next((p for p in parents if p["state"] in TERMINAL - {"done"}), None)
                if broken:
                    self._finish(db, r, "blocked", error=f"前序 {broken['id']} 状态为 {broken['state']}，没有可交接的成功结果。", code="dependency")
                    continue
                if any(p["state"] != "done" for p in parents):
                    continue
                info = self._one(db, "rooms", r["room"])
                notes = list(reversed([dict(n) for n in db.execute("SELECT id,recipient,body FROM notes WHERE room=? AND recipient IN ('all',?) ORDER BY id DESC LIMIT 12", (r["room"], agent))]))
                packet = {"goal": info["goal"], "brief": info["brief"], "workspace": info["workspace"], "agent": agent, "task": r["task"], "refs": r["refs"], "notes": notes, "upstream": [{"id": p["id"], "agent": p["agent"], "task": p["task"], "handoff": p["handoff"]} for p in parents]}
                spec = db.execute('SELECT data FROM run_assignments WHERE run_id=?',(r['id'],)).fetchone()
                history = self._resume_context(self._history(db,r['id']))
                packet.update(run_id=r['id'], turn=1+len(history), assignment=json.loads(spec[0]) if spec else {})
                deadline = db.execute('SELECT seconds FROM run_deadlines WHERE run_id=?',(r['id'],)).fetchone()
                packet['turn_timeout_seconds'] = deadline[0] if deadline is not None else (0 if agent == "codex" else default_timeout)
                if agent == "codex":
                    cap = contract.checked_codex_sandbox(codex_sandbox)
                    row = db.execute('SELECT requested FROM run_codex_sandboxes WHERE run_id=?', (r['id'],)).fetchone()
                    requested = row[0] if row else "read-only"
                    # A resumed read-only turn cannot gain write access just because a new host claimed it.
                    previous = (r['packet'] or {}).get('codex_sandbox', requested)
                    effective = 'read-only' if 'read-only' in (cap, requested, previous) else 'workspace-write'
                    packet.update(requested_codex_sandbox=requested, codex_sandbox=effective,
                                  parent_help_enabled=self._reverse_help(r))
                packet['turn_started_at'] = time.time()
                packet['feedback'] = self._pack_feedback(db, r['id'], packet['turn'])
                options = db.execute('SELECT requested,effort FROM run_models WHERE run_id=?',(r['id'],)).fetchone()
                if options:
                    packet.update({k:v for k,v in zip(('requested_model','reasoning_effort'), options) if v})
                if history:
                    # Keep the notes this same run already saw even after the 12-note room window rolls over.
                    seen = {n['id']:n for n in (r['packet'] or {}).get('notes', [])}
                    seen.update((n['id'], n) for n in notes)
                    packet['notes'] = [seen[i] for i in sorted(seen)]
                    packet['backend_history'] = history
                db.execute("UPDATE runs SET state='running',started=COALESCE(started,?),packet=?,answer=NULL,provider_id=NULL WHERE id=?", (time.time(), dump(packet), r["id"]))
                db.execute("UPDATE run_models SET reported=NULL WHERE run_id=?",(r['id'],))
                self._event(db, r["room"], r["id"], "running", f"领取任务 · {len(parents)} 份交接 / {len(notes)} 条留言")
                return self._one(db, "runs", r["id"])
        return None

    def activity(self, r, message, kind="activity"):
        with self.connection(True) as db:
            if kind == "model":
                db.execute("INSERT INTO run_models(run_id,reported) VALUES(?,?) ON CONFLICT(run_id) DO UPDATE SET reported=excluded.reported",(r["id"],message))
            self._event(db, r["room"], r["id"], kind, message)

    def _finish(self, db, r, state, *, answer=None, provider_id=None, error=None, code=None):
        h = None
        if state == 'done':
            try:
                receipt = handoff(answer)
                if 'backend_request' in receipt:
                    if self._reverse_help(r):
                        prior = r['packet'].get('backend_history', [])
                        if any(h['request'] == receipt['backend_request'] for h in prior):
                            raise InvalidBackendRequest('Gemini 已提交相同请求的回执；请核对 backend_history 中的交付。')
                    elif self.parent_label == 'Antigravity' or r['agent'] != 'antigravity':
                        raise InvalidBackendRequest('此后端回传入口不属于当前工单。')
                self._record_feedback_responses(db, r, receipt)
                if 'backend_request' in receipt:
                    self._pause(db,r,receipt,answer,provider_id); return
                h = dump(receipt)
            except InvalidBackendRequest as exc:
                state, error, code = 'failed', str(exc), 'invalid_backend_request'
        db.execute("UPDATE runs SET state=?,ended=?,handoff=?,answer=?,provider_id=?,error=?,error_code=? WHERE id=?", (state, time.time(), h, answer, provider_id, error, code, r["id"]))
        title = {"done":"已提交交接单", "failed":"运行失败", "cancelled":"已取消", "blocked":"等待的前序未能交付", "interrupted":"进程中断，未自动重跑"}[state]
        self._event(db, r["room"], r["id"], state, title)

    def finish(self, key, state, *, turn=None, **values):
        with self.connection(True) as db:
            r = self._one(db, "runs", key)
            if turn is not None and (r["packet"] or {}).get("turn", 1) != turn:
                return  # A delayed callback must not finish a newer turn.
            if r["state"] == "cancelling":
                self._finish(db, r, "cancelled")
            elif r["state"] == "running":
                self._finish(db, r, state, **values)

    def cancel(self, key):
        with self.connection(True) as db:
            r = self._one(db, "runs", key)
            workers = [b['worker_id'] for b in self._history(db,key) if b['state']=='cancelled' and b['worker_id']] if r['state']=='cancelled' else []
            if r['state']=='waiting_backend':
                workers = [t['worker_id'] for t in self._history(db,key) if t['state']=='assigned']
                db.execute("UPDATE backend_requests SET state='cancelled',updated=? WHERE run_id=? AND state IN ('pending','claimed','assigned')",(time.time(),key))
                self._event(db,r['room'],key,'backend_cancelled',f'取消协助请求；已派出的子代理由父 {self.parent_label} 收尾。' if self._reverse_help(r) else '取消后端请求；已派出的子代理由父 Codex 收尾。')
            if r["state"] in ("queued", "waiting_backend"):
                self._finish(db, r, "cancelled")
            elif r["state"] == "running":
                db.execute("UPDATE runs SET state='cancelling' WHERE id=?", (key,))
                self._event(db, r["room"], key, "cancelling", f"{self.parent_label} 请求停止")
            return {"id": key, "state": self._one(db, "runs", key)["state"], "workers_to_stop": workers}

    def recover(self, agent):
        # Only the process holding the lane lock may recover its previous owner's work.
        with self.connection(True) as db:
            for row in db.execute("SELECT * FROM runs WHERE agent=? AND state IN ('running','cancelling')", (agent,)).fetchall():
                r = record(row)
                self._finish(db, r, "cancelled" if r["state"] == "cancelling" else "interrupted", error="上一个调度进程已退出；请先核对工作区，再决定是否重新派单。", code="interrupted")
