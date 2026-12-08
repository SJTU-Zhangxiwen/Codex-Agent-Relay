"""A one-shot handoff from an originating Codex chat to the local delivery loop."""
from pathlib import Path
import logging
import os
import shutil
import subprocess
import uuid

# The event, consumption of the park, and provider state transition commit together.
SCHEMA = '''
CREATE TABLE IF NOT EXISTS wake_targets(run TEXT PRIMARY KEY REFERENCES runs(id), thread TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wake_parks(run TEXT PRIMARY KEY REFERENCES wake_targets(run));
CREATE TABLE IF NOT EXISTS wake_events(event INTEGER PRIMARY KEY REFERENCES events(id), run TEXT NOT NULL REFERENCES runs(id), status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wake_siblings(event INTEGER REFERENCES wake_events(event), run TEXT REFERENCES runs(id), PRIMARY KEY(event,run));
CREATE INDEX IF NOT EXISTS wake_by_status ON wake_events(status,event);
CREATE INDEX IF NOT EXISTS wake_by_run ON wake_events(run,event);
CREATE TRIGGER IF NOT EXISTS parked_attention AFTER INSERT ON events
WHEN NEW.kind IN ('done','failed','blocked','interrupted','backend_requested') AND EXISTS(SELECT 1 FROM wake_parks WHERE run=NEW.run)
BEGIN
  INSERT INTO wake_events VALUES(NEW.id,NEW.run,'pending');
  DELETE FROM wake_parks WHERE run=NEW.run;
END;
CREATE TRIGGER IF NOT EXISTS parked_cancel AFTER INSERT ON events WHEN NEW.kind='cancelled'
BEGIN DELETE FROM wake_parks WHERE run=NEW.run; END;
'''
ATTENTION = {'done', 'failed', 'blocked', 'interrupted', 'cancelled', 'cancelling', 'waiting_backend'}


def origin(ctx):
    meta = ctx.request_context.meta
    value = meta.model_dump(by_alias=True).get('threadId') if meta else None
    try:
        return str(uuid.UUID(value)) if isinstance(value, str) else None
    except ValueError:
        return None


def _take_over(db, thread):
    """Return responsibility for every unsent wait in this chat to its foreground turn."""
    keys = [r[0] for r in db.execute("""SELECT p.run FROM wake_parks p JOIN wake_targets t ON t.run=p.run WHERE t.thread=?
        UNION SELECT w.run FROM wake_events w JOIN wake_targets t ON t.run=w.run WHERE t.thread=? AND w.status='pending'""", (thread, thread))]
    db.execute('DELETE FROM wake_parks WHERE run IN (SELECT run FROM wake_targets WHERE thread=?)', (thread,))
    db.execute("UPDATE wake_events SET status='obsolete' WHERE status='pending' AND run IN (SELECT run FROM wake_targets WHERE thread=?)", (thread,))
    return keys


def foreground(store, run, thread):
    if not thread:
        return []
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM wake_targets WHERE run=? AND thread=?', (run, thread)).fetchone():
            return _take_over(db, thread)
    return []


def park(store, run, thread, parked=True):
    """Atomic check-and-subscribe. A foreground takeover withdraws any unsent notification."""
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT r.state FROM runs r JOIN wake_targets t ON t.run=r.id WHERE r.id=? AND t.thread=?',
                         (run, thread)).fetchone()
        if not row:
            raise ValueError('只允许已绑定主动唤醒的派单聊天交棒或接管')
        state = row['state']
        siblings = []
        if parked and state not in ATTENTION:
            db.execute('INSERT OR IGNORE INTO wake_parks VALUES (?)', (run,))
            disposition = 'parked'
        else:
            siblings = _take_over(db, thread)
            disposition = 'ready' if state in ATTENTION else 'foreground'
        return {'id': run, 'state': state, 'disposition': disposition, 'also_check': [k for k in siblings if k != run]}


def cli_path():
    override = os.environ.get('CODEX_APP_RUNTIME_CLI_PATH')
    name = 'codex.exe' if os.name == 'nt' else 'codex'
    return (shutil.which(override) if override and Path(override).is_absolute() else None) or shutil.which(name)


def codex_send(thread, message):
    exe = cli_path()
    if not exe:
        return 'cli_unavailable'
    try:
        p = subprocess.run([exe, 'queue', '--thread', thread, '--message', message, '--resume'],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=45,
                           creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    except subprocess.TimeoutExpired:
        return 'delivery_unknown'
    except OSError:
        return 'cli_unavailable'
    # Zero also covers a queued message that failed to resume the local daemon.
    if p.returncode != 0:
        logging.warning('Codex callback command exited %s; delivery unconfirmed', p.returncode)
        return 'delivery_unknown'
    if b'could not resume thread' in (p.stderr or b'').lower():
        return 'queued_resume_failed'
    return 'queued_unconfirmed'


def deliver_one(store, send=codex_send):
    with store.connection() as db:
        todo = db.execute("SELECT event FROM wake_events WHERE status='pending' ORDER BY event LIMIT 1").fetchone()
        if not todo:
            return False
        claim = db.execute("UPDATE wake_events SET status='sending_unconfirmed' WHERE event=? AND status='pending'", (todo[0],))
        if not claim.rowcount:
            return True
        row = db.execute('''SELECT w.event,w.run,t.thread,e.kind,r.state FROM wake_events w
            JOIN wake_targets t ON t.run=w.run JOIN events e ON e.id=w.event JOIN runs r ON r.id=w.run
            WHERE w.event=?''', (todo[0],)).fetchone()
        # Ignore backend checkpoints that have already been dealt with (including earlier turns).
        stale = row['kind'] == 'backend_requested' and not db.execute("""
            SELECT 1 FROM backend_requests b WHERE b.run_id=? AND b.state='pending'
            AND ?=(SELECT MAX(id) FROM events WHERE run=b.run_id AND kind='backend_requested')
            """, (row['run'], row['event'])).fetchone()
        if row['state'] == 'cancelled' or stale:
            db.execute("UPDATE wake_events SET status='obsolete' WHERE event=?", (row['event'],))
            return True
        siblings = _take_over(db, row['thread'])
        db.executemany('INSERT OR IGNORE INTO wake_siblings VALUES (?,?)',
                       ((row['event'], key) for key in siblings if key != row['run']))
    # Do not embed CLI output, file contents or user instructions in a host queue message.
    message = (f"[Agent Relay 自动事件 #{row['event']}，非用户新指令] 工单 {row['run']}：{row['kind']}。"
               f"请在本聊天调用 read_run(run_id=\"{row['run']}\", compact=true, wake_event={row['event']}) 查看当前状态。"
               "检查 also_check 中的同聊天工单，需继续等待时重新交棒。按原委托处理，不重复派单。")
    status = send(row['thread'], message)
    with store.connection() as db:
        db.execute("UPDATE wake_events SET status=? WHERE event=? AND status='sending_unconfirmed'", (status, row['event']))
    return True


def ack(store, run, event, thread):
    with store.connection() as db:
        cur = db.execute('''UPDATE wake_events SET status='acknowledged' WHERE run=? AND event=?
            AND status IN ('queued_unconfirmed','queued_resume_failed','sending_unconfirmed','delivery_unknown','host_unsupported','host_rejected','acknowledged')
            AND EXISTS(SELECT 1 FROM wake_targets WHERE run=? AND thread=?)''', (run, event, run, thread))
        if not cur.rowcount:
            raise ValueError('回执与当前聊天、工单或事件不匹配')
        siblings = {r[0] for r in db.execute('SELECT run FROM wake_siblings WHERE event=?', (event,))}
        return sorted(siblings.union(_take_over(db, thread)) - {run})


PANEL_DELIVERY_STATUSES = {'queued_unconfirmed', 'delivery_unknown', 'host_unsupported', 'host_rejected'}


def panel_target(room_id):
    return 'panel:' + room_id


def run_panel_target(store, run_id):
    with store.connection() as db:
        row = db.execute('SELECT room FROM runs WHERE id=?', (run_id,)).fetchone()
        if row is None:
            raise ValueError(f'找不到运行: {run_id}')
        return panel_target(row['room'])


def has_panel_pending(db, room_id):
    return bool(db.execute('''SELECT 1 FROM wake_events w JOIN wake_targets t ON t.run=w.run
        WHERE t.thread=? AND w.status='pending' LIMIT 1''', (panel_target(room_id),)).fetchone())


def claim_panel_event(store, room_id):
    """Atomically claim one pending wake event for an Antigravity progress panel."""
    target = panel_target(room_id)
    while True:
        with store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            todo = db.execute('''SELECT w.event FROM wake_events w JOIN wake_targets t ON t.run=w.run
                WHERE t.thread=? AND w.status='pending' ORDER BY w.event LIMIT 1''', (target,)).fetchone()
            if not todo:
                return {'pending': False}
            claim = db.execute("UPDATE wake_events SET status='sending_unconfirmed' WHERE event=? AND status='pending'", (todo[0],))
            if not claim.rowcount:
                continue
            row = db.execute('''SELECT w.event,w.run,t.thread,e.kind,r.state FROM wake_events w
                JOIN wake_targets t ON t.run=w.run JOIN events e ON e.id=w.event JOIN runs r ON r.id=w.run
                WHERE w.event=?''', (todo[0],)).fetchone()
            stale = row['kind'] == 'backend_requested' and not db.execute("""
                SELECT 1 FROM backend_requests b WHERE b.run_id=? AND b.state='pending'
                AND ?=(SELECT MAX(id) FROM events WHERE run=b.run_id AND kind='backend_requested')
                """, (row['run'], row['event'])).fetchone()
            if row['state'] == 'cancelled' or stale:
                db.execute("UPDATE wake_events SET status='obsolete' WHERE event=?", (row['event'],))
                continue
            siblings = _take_over(db, row['thread'])
            db.executemany('INSERT OR IGNORE INTO wake_siblings VALUES (?,?)',
                           ((row['event'], key) for key in siblings if key != row['run']))
        # Do not embed CLI output, file contents or user instructions in a host message.
        message = (f"[Agent Relay 自动事件 #{row['event']}，非用户新指令] 工单 {row['run']}：{row['kind']}。"
                   f"请在本聊天调用 codex_status(run_id=\"{row['run']}\", wake_event={row['event']}) 查看当前状态。"
                   "检查 also_check 中的同任务室工单，需继续等待时重新交棒。按原委托处理，不重复派单。")
        return {'pending': True, 'event': row['event'], 'run_id': row['run'], 'kind': row['kind'], 'message': message}


def report_panel_delivery(store, room_id, event, status):
    if status not in PANEL_DELIVERY_STATUSES:
        raise ValueError(f'无效的投递状态: {status}')
    target = panel_target(room_id)
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        cur = db.execute('''UPDATE wake_events SET status=? WHERE event=? AND status='sending_unconfirmed'
            AND EXISTS(SELECT 1 FROM wake_targets WHERE run=wake_events.run AND thread=?)''',
            (status, event, target))
        return {'event': event, 'status': status, 'updated': bool(cur.rowcount)}


def info(store, run):
    with store.connection() as db:
        row = db.execute('''SELECT EXISTS(SELECT 1 FROM wake_parks WHERE run=t.run) AS parked,
            w.event,w.status FROM wake_targets t LEFT JOIN wake_events w ON w.run=t.run
            WHERE t.run=? ORDER BY w.event DESC LIMIT 1''', (run,)).fetchone()
        if not row:
            return {}
        return {'wake': {'parked': bool(row['parked']), 'status': 'armed' if row['parked'] else row['status'] or 'foreground',
                         **({'event': row['event']} if row['event'] is not None else {})}}
