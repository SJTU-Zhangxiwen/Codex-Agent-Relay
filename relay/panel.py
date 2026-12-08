"""Read-only thread panel: bind by host conversation, never by latest workspace."""
from hashlib import sha256
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import Context
from mcp.types import ToolAnnotations

from . import wake

URI = 'ui://agent-relay/progress.html'
MIME = 'text/html;profile=mcp-app'


def session_key(ctx):
    meta = ctx.request_context.meta
    fields = meta.model_dump(by_alias=True) if meta else {}
    for name in ('threadId', 'openai/session'):
        value = fields.get(name)
        if isinstance(value, str) and value:
            return sha256((name + ':' + value).encode()).hexdigest()
    return None


def _room_allowed(store, session, room_id):
    if not room_id:
        return False
    if not session:
        return True
    with store.connection() as db:
        current = db.execute('SELECT room FROM panel_bindings WHERE session=?', (session,)).fetchone()
        return bool(current and current[0] == room_id)


def snapshot(store, session, room_id=None, *, select=False, include_wake=False):
    empty = dict(bound=False, room_id=None, goal='', runs=[], **({'wake_pending': False} if include_wake else {}))
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE' if session and room_id and select else 'BEGIN')
        current = db.execute('SELECT room FROM panel_bindings WHERE session=?', (session,)).fetchone() if session else None
        if not room_id:
            room_id = current[0] if current else None
        elif session and not select and (not current or current[0] != room_id):
            return empty
        if not room_id:
            return empty
        room = db.execute('SELECT goal FROM rooms WHERE id=?', (room_id,)).fetchone()
        if not room:
            return empty
        if select and session:
            db.execute('INSERT INTO panel_bindings VALUES (?,?) ON CONFLICT(session) DO UPDATE SET room=excluded.room', (session, room_id))
        rows = db.execute('''SELECT r.id,r.agent,substr(r.task,1,240) AS task,r.state,
            m.requested AS requested_model,m.reported AS reported_model,m.effort,
            (SELECT substr(message,1,240) FROM events WHERE run=r.id AND kind IN ('activity','model','running','done','failed','waiting_backend','cancelled','interrupted','blocked') ORDER BY id DESC LIMIT 1) AS latest_activity,
            (SELECT substr(message,1,1000) FROM events WHERE run=r.id AND kind='public_text' ORDER BY id DESC LIMIT 1) AS latest_public,
            (SELECT at FROM events WHERE run=r.id ORDER BY id DESC LIMIT 1) AS updated_at
            FROM runs r LEFT JOIN run_models m ON m.run_id=r.id WHERE r.room=? ORDER BY
            CASE r.state WHEN 'waiting_backend' THEN 0 WHEN 'running' THEN 1 WHEN 'queued' THEN 2 ELSE 3 END,r.created DESC''', (room_id,))
        extra = {'wake_pending': wake.has_panel_pending(db, room_id)} if include_wake else {}
        return dict(bound=True, room_id=room_id, goal=room[0], runs=[dict(r) for r in rows], **extra)


def register(mcp, store, *, host="codex"):
    @mcp.resource(URI, mime_type=MIME)
    def progress_html() -> str:
        return (Path(__file__).parent / 'ui/progress.html').read_text(encoding='utf-8')

    include_wake = host == 'antigravity'
    ext = ({'com.google.antigravity/ui': {'entrypoints': [{'type':'aux_pane','title':'代理进展'}]}}
           if host == 'antigravity' else {'openai/ui': {'entrypoints': [{'type':'thread'}]}})
    @mcp.tool(title='代理进展', meta={'ui': {'resourceUri': URI}, **ext})
    def open_progress_panel(ctx: Context, room_id: str | None = None) -> dict[str, Any]:
        """Open this chat's progress panel. Optionally select its exact Relay room; never guess from workspace."""
        return snapshot(store, session_key(ctx), room_id, select=bool(room_id), include_wake=include_wake)

    @mcp.tool(title='读取代理进展', annotations=ToolAnnotations(readOnlyHint=True), meta={'ui': {'visibility': ['app']}})
    def panel_snapshot(ctx: Context, room_id: str | None = None) -> dict[str, Any]:
        """Read the bound room's current public activity without running any model."""
        return snapshot(store, session_key(ctx), room_id, include_wake=include_wake)

    if include_wake:
        @mcp.tool(title='认领面板唤醒事件', meta={'ui': {'visibility': ['app']}})
        def panel_claim_wake(ctx: Context, room_id: str) -> dict[str, Any]:
            """Atomically claim one pending wake event for the bound progress panel."""
            if not _room_allowed(store, session_key(ctx), room_id):
                return {'pending': False}
            return wake.claim_panel_event(store, room_id)

        @mcp.tool(title='回报面板唤醒投递状态', meta={'ui': {'visibility': ['app']}})
        def panel_report_wake(ctx: Context, room_id: str, event: int, status: str) -> dict[str, Any]:
            """Record whether the panel delivered the claimed wake message to the host chat."""
            if not _room_allowed(store, session_key(ctx), room_id):
                return {'event': event, 'status': status, 'updated': False}
            return wake.report_panel_delivery(store, room_id, event, status)
