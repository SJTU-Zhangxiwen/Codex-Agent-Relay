"""Read-only progress panel: chat binding with room switcher and global overview."""
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import Context
from mcp.types import ToolAnnotations

from . import wake

URI = 'ui://agent-relay/progress.html'
MIME = 'text/html;profile=mcp-app'
ROOM_LIST_LIMIT = 50
GLOBAL_RUN_LIMIT = 100

_ROOM_SUMMARY_SQL = '''SELECT r.id, substr(r.goal,1,200) AS goal, r.workspace, r.created,
    (SELECT COUNT(*) FROM runs x WHERE x.room=r.id) AS run_count,
    (SELECT COUNT(*) FROM runs x WHERE x.room=r.id AND x.state IN ('waiting_backend','running','queued','cancelling')) AS active_count,
    COALESCE((SELECT MAX(e.at) FROM events e WHERE e.room=r.id), r.created) AS updated_at
    FROM rooms r'''

_RUN_SELECT_SQL = '''SELECT r.id, r.room AS room_id, substr(rm.goal,1,200) AS room_goal, rm.workspace AS room_workspace,
    r.agent, substr(r.task,1,240) AS task, r.state,
    m.requested AS requested_model, m.reported AS reported_model, m.effort,
    (SELECT substr(message,1,240) FROM events WHERE run=r.id AND kind IN ('activity','model','running','done','failed','waiting_backend','cancelled','interrupted','blocked') ORDER BY id DESC LIMIT 1) AS latest_activity,
    (SELECT substr(message,1,1000) FROM events WHERE run=r.id AND kind='public_text' ORDER BY id DESC LIMIT 1) AS latest_public,
    COALESCE((SELECT at FROM events WHERE run=r.id ORDER BY id DESC LIMIT 1), r.created) AS updated_at
    FROM runs r JOIN rooms rm ON rm.id=r.room LEFT JOIN run_models m ON m.run_id=r.id'''

_STATE_ORDER_SQL = "CASE r.state WHEN 'waiting_backend' THEN 0 WHEN 'running' THEN 1 WHEN 'queued' THEN 2 WHEN 'cancelling' THEN 2 ELSE 3 END"


def session_key(ctx):
    meta = ctx.request_context.meta
    fields = meta.model_dump(by_alias=True) if meta else {}
    for name in ('threadId', 'openai/session'):
        value = fields.get(name)
        if isinstance(value, str) and value:
            return sha256((name + ':' + value).encode()).hexdigest()
    return None


def _workspace_name(path):
    if not path:
        return ''
    return Path(path).name or path


def _room_allowed(store, session, room_id):
    if not room_id:
        return False
    if not session:
        return True
    with store.connection() as db:
        current = db.execute('SELECT room FROM panel_bindings WHERE session=?', (session,)).fetchone()
        return bool(current and current[0] == room_id)


def _format_room(row, pending_rooms, include_wake):
    item = dict(row)
    item['workspace_name'] = _workspace_name(item.get('workspace', ''))
    if include_wake:
        item['wake_pending'] = item['id'] in pending_rooms
    return item


def _format_run(row):
    item = dict(row)
    item['room_workspace_name'] = _workspace_name(item.get('room_workspace', ''))
    return item


def _list_rooms(db, pending_rooms, include_wake, ensure_ids=()):
    rows = db.execute(_ROOM_SUMMARY_SQL + ''' ORDER BY
        CASE WHEN (SELECT COUNT(*) FROM runs x WHERE x.room=r.id AND x.state IN ('waiting_backend','running','queued','cancelling')) > 0 THEN 0 ELSE 1 END,
        updated_at DESC, r.created DESC LIMIT ?''', (ROOM_LIST_LIMIT,))
    items = [_format_room(r, pending_rooms, include_wake) for r in rows]
    seen = {item['id'] for item in items}
    for rid in ensure_ids:
        if rid and rid not in seen:
            extra = db.execute(_ROOM_SUMMARY_SQL + ' WHERE r.id=?', (rid,)).fetchone()
            if extra:
                items.append(_format_room(extra, pending_rooms, include_wake))
                seen.add(rid)
    return items


def snapshot(store, session, room_id=None, *, select=False, include_wake=False, scope='auto'):
    mode = scope if scope in ('auto', 'room', 'all') else 'auto'
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE' if session and room_id and select else 'BEGIN')
        current = db.execute('SELECT room FROM panel_bindings WHERE session=?', (session,)).fetchone() if session else None
        bound_room_id = current[0] if current else None
        if bound_room_id and not db.execute('SELECT 1 FROM rooms WHERE id=?', (bound_room_id,)).fetchone():
            bound_room_id = None
        pending_rooms = {
            row[0][6:] for row in db.execute(
                "SELECT DISTINCT t.thread FROM wake_events w JOIN wake_targets t ON t.run=w.run "
                "WHERE w.status='pending' AND t.thread LIKE 'panel:%'"
            )
        } if include_wake else set()

        def wake_field(value):
            return {'wake_pending': value} if include_wake else {}

        if mode == 'all':
            rooms = _list_rooms(db, pending_rooms, include_wake, ensure_ids=(bound_room_id,))
            rows = db.execute(f'{_RUN_SELECT_SQL} ORDER BY {_STATE_ORDER_SQL}, updated_at DESC, r.created DESC LIMIT ?', (GLOBAL_RUN_LIMIT,))
            return dict(scope='all', bound=False, bound_room_id=bound_room_id, room_id=None, goal='', workspace='',
                        rooms=rooms, runs=[_format_run(r) for r in rows], **wake_field(False))

        target_room_id = room_id or bound_room_id
        if not target_room_id:
            rooms = _list_rooms(db, pending_rooms, include_wake)
            if mode == 'auto':
                rows = db.execute(f'{_RUN_SELECT_SQL} ORDER BY {_STATE_ORDER_SQL}, updated_at DESC, r.created DESC LIMIT ?', (GLOBAL_RUN_LIMIT,))
                return dict(scope='all', bound=False, bound_room_id=None, room_id=None, goal='', workspace='',
                            rooms=rooms, runs=[_format_run(r) for r in rows], **wake_field(False))
            return dict(scope='room', bound=False, bound_room_id=None, room_id=None, goal='', workspace='',
                        rooms=rooms, runs=[], **wake_field(False))

        room = db.execute('SELECT goal, workspace FROM rooms WHERE id=?', (target_room_id,)).fetchone()
        if not room:
            rooms = _list_rooms(db, pending_rooms, include_wake, ensure_ids=(bound_room_id,))
            return dict(scope='room', bound=False, bound_room_id=bound_room_id, room_id=None, goal='', workspace='',
                        rooms=rooms, runs=[], **wake_field(False))

        if select and session:
            db.execute('INSERT INTO panel_bindings VALUES (?,?) ON CONFLICT(session) DO UPDATE SET room=excluded.room', (session, target_room_id))
            bound_room_id = target_room_id

        rooms = _list_rooms(db, pending_rooms, include_wake, ensure_ids=(target_room_id, bound_room_id))
        rows = db.execute(f'{_RUN_SELECT_SQL} WHERE r.room=? ORDER BY {_STATE_ORDER_SQL}, r.created DESC', (target_room_id,))
        is_bound = (bound_room_id == target_room_id) if session else True
        return dict(scope='room', bound=is_bound, bound_room_id=bound_room_id, room_id=target_room_id,
                    goal=room['goal'], workspace=room['workspace'], rooms=rooms,
                    runs=[_format_run(r) for r in rows], **wake_field(target_room_id in pending_rooms))


def register(mcp, store, *, host="codex"):
    @mcp.resource(URI, mime_type=MIME)
    def progress_html() -> str:
        return (Path(__file__).parent / 'ui/progress.html').read_text(encoding='utf-8')

    include_wake = host == 'antigravity'
    ext = ({'com.google.antigravity/ui': {'entrypoints': [
        {'type': 'aux_pane', 'title': '代理进展'},
        {'type': 'global', 'title': '代理进展'},
    ]}} if host == 'antigravity' else {'openai/ui': {'entrypoints': [{'type': 'thread'}]}})

    @mcp.tool(title='代理进展', meta={'ui': {'resourceUri': URI}, **ext})
    def open_progress_panel(ctx: Context, room_id: str | None = None) -> dict[str, Any]:
        """Open the progress panel. Shows this chat's room when bound or selected, or a global overview with a room switcher."""
        return snapshot(store, session_key(ctx), room_id, select=bool(room_id), include_wake=include_wake)

    @mcp.tool(title='读取代理进展', annotations=ToolAnnotations(readOnlyHint=True), meta={'ui': {'visibility': ['app']}})
    def panel_snapshot(ctx: Context, room_id: str | None = None, scope: Literal['auto', 'room', 'all'] = 'auto') -> dict[str, Any]:
        """Read current public activity for a selected room or across all rooms without running any model."""
        return snapshot(store, session_key(ctx), room_id, include_wake=include_wake, scope=scope)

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
