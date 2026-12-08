"""Antigravity -> Codex: a persistent Relay desk with its own ledger and CLI lane."""
import argparse
import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from urllib.request import url2pathname

from mcp import types
from mcp.server.fastmcp import Context, FastMCP
from pydantic import BaseModel

from relay import panel, wake
from relay.artifacts import record_artifact
from relay.scheduler import Scheduler
from relay.store import Store, TERMINAL

ATTENTION = TERMINAL | {"waiting_backend"}

Mode = Literal['read-only', 'workspace-write']
Effort = Literal['low', 'medium', 'high', 'xhigh']


class Assignment(BaseModel):
    context: str = ''
    scope: list[str] = []
    out_of_scope: list[str] = []
    deliverables: list[str] = []
    acceptance: list[str] = []


def default_data_dir():
    base = os.environ.get('LOCALAPPDATA') or os.environ.get('XDG_STATE_HOME') or Path.home()/'.local/state'
    return Path(base)/'AgentRelay'/'antigravity-to-codex'


async def host_workspace(ctx, explicit, fallback):
    if explicit is not None:
        path = Path(explicit).expanduser()
        if not path.is_absolute() or not path.is_dir():
            raise ValueError('Pass the absolute path of the open project folder.')
        return path.resolve(), 'explicit'
    session = ctx.request_context.session
    if session.check_client_capability(types.ClientCapabilities(roots=types.RootsCapability())):
        result = await asyncio.wait_for(session.list_roots(), 5)
        roots = set()
        for root in result.roots:
            u = urlsplit(str(root.uri))
            if u.scheme == 'file' and u.netloc in ('', 'localhost'):
                p = Path(url2pathname(u.path))
                if p.is_absolute() and p.is_dir():
                    roots.add(p.resolve())
        if len(roots) == 1:
            return roots.pop(), 'host'
        if result.roots:
            raise ValueError('Pass the intended local project folder explicitly; no unique local root.')
    if fallback is None:
        raise ValueError('The host did not report a workspace. Pass the current project path.')
    return fallback, 'installation fallback'


def make_mcp(workspace, codex, sandbox='read-only', command_prefix=(), data_dir=None):
    fallback = Path(workspace).resolve(strict=True) if workspace is not None else None
    if fallback is not None and not fallback.is_dir():
        raise ValueError('Expected a workspace directory')
    store = Store(data_dir or default_data_dir(), parent_label='Antigravity')
    @asynccontextmanager
    async def lifespan(_):
        scheduler = Scheduler(store, agents=('codex',), codex_command=(codex,*command_prefix), codex_sandbox=sandbox)
        scheduler.start()
        try:
            yield {}
        finally:
            await asyncio.to_thread(scheduler.close)

    mcp = FastMCP('codex-cli', lifespan=lifespan, log_level='WARNING', instructions=(
        'When the user asks to let Codex do something, delegate it, not a simulation. Use the actual project path from this chat. '
        'Open a room for this goal or reuse the same chat’s known room. Dispatch once, use workspace-write only for requested edits; '
        'pass context, refs, acceptance, and high effort for engineering. Keep run IDs yourself; independent tasks can overlap. '
        'Read the original run to completion using codex_wait in one tool call, or let the user continue if they wanted background work. '
        'For optional side-pane wake on background runs, open_progress_panel(room_id), dispatch with wake_on_attention=true, and call codex_park(run_id) as the last step before ending the turn. '
        'Open the progress panel with its exact room_id. Verify the delivered files/checks yourself and summarize in the user’s language. '
        'At waiting_backend handle the scoped request, then return its receipt and wait on the original ID. Never promise wake when the side panel is closed or automatically rerun interrupted work.'))
    panel.register(mcp, store, host="antigravity")

    @mcp.tool()
    async def codex_info(ctx: Context) -> dict:
        """Resolve the project (host root if available) and show the maximum allowed sandbox, without dispatch."""
        try:
            path, source = await host_workspace(ctx,None,fallback)
        except ValueError as e:
            path, source = None, str(e)
        return {'workspace':str(path) if path else None,'workspace_source':source,'sandbox':sandbox,'codex':str(codex),'default_run_sandbox':'read-only'}

    @mcp.tool()
    async def codex_open_room(ctx: Context, goal: str, workspace: str | None = None, brief: str = '') -> dict:
        """Open a room for this conversation's project and goal. Pass the current absolute project path when known."""
        path, source = await host_workspace(ctx,workspace,fallback)
        if source == 'installation fallback' and sandbox == 'workspace-write':
            raise ValueError('Pass this chat’s project path explicitly before opening a writable-capable room.')
        return {**store.room(str(path),goal,brief,panel_session=panel.session_key(ctx)), 'workspace_source':source}

    @mcp.tool()
    def codex_rooms() -> dict:
        """Find earlier rooms across reconnects. Match the project AND goal; never guess the latest chat."""
        return {'rooms':store.rooms()}

    @mcp.tool()
    async def codex_dispatch(ctx: Context, task: str, model: str | None = None, room_id: str | None = None,
                             workspace: str | None = None, sandbox_mode: Mode = 'read-only', effort: Effort | None = 'high',
                             after: list[str] | None = None, refs: list[str] | None = None, assignment: Assignment | None = None,
                             feedback_ids: list[str] | None = None, wake_on_attention: bool = False) -> dict:
        """Start one real Codex job; returns immediately. Only requested edits use sandbox_mode='workspace-write'. Use after only for required successful upstream receipts. Set wake_on_attention=true to bind this room for an optional side-pane wake via codex_park."""
        if not task.strip() or (model is not None and (not model.strip() or model.startswith('-'))):
            raise ValueError('Provide a task and a valid model name.')
        if sandbox_mode == 'workspace-write' and sandbox != sandbox_mode:
            raise ValueError('This installation is read-only; no job was dispatched.')
        if not room_id:
            path, source = await host_workspace(ctx, workspace, fallback)
            if source == 'installation fallback' and sandbox_mode == 'workspace-write':
                raise ValueError('Pass the actual project directory for edits. No job was dispatched.')
            room_id = store.room(str(path),task,panel_session=panel.session_key(ctx))['id']
        elif workspace and Path(workspace).resolve() != Path(store.board(room_id)['room']['workspace']):
            raise ValueError('The selected room belongs to a different workspace.')
        target = wake.panel_target(room_id) if wake_on_attention else None
        result = store.dispatch(room_id,'codex',task,after or (),refs or (),assignment.model_dump() if assignment else None,
                                model=model,effort=effort,feedback_ids=feedback_ids or (),wake_thread=target,codex_sandbox=sandbox_mode)
        store.ensure_transcript(result['id'])
        extra = {'wake': {'status': 'foreground', 'parked': False, 'transport': 'progress_panel'}} if target else {}
        return {**result,'sandbox':sandbox_mode,**extra}

    @mcp.tool()
    def codex_park(run_id: str, parked: bool = True) -> dict:
        """Call as the last step before ending the turn when waiting on a wake_on_attention run with the progress panel open. 'ready': read now. 'parked': end the turn; one attention event can trigger a side-pane message callback. Pass parked=false to resume foreground work."""
        return wake.park(store, run_id, wake.run_panel_target(store, run_id), parked)

    @mcp.tool()
    async def codex_status(run_id: str, wait_seconds: float = 0, include_packet: bool = False, wake_event: int | None = None) -> dict:
        """Read public progress, model, transcript and final answer by original ID, including after reconnect. One wait is at most 25s; it does not limit job duration. Pass wake_event when handling a panel wake callback."""
        target = wake.run_panel_target(store, run_id)
        siblings = (wake.ack(store, run_id, wake_event, target) if wake_event is not None
                    else [key for key in wake.foreground(store, run_id, target) if key != run_id])
        extra = {'also_check': siblings} if siblings else {}
        end = asyncio.get_running_loop().time() + min(25,max(0,wait_seconds))
        while store.state(run_id) not in ATTENTION:
            remaining = end - asyncio.get_running_loop().time()
            if remaining <= 0: break
            await asyncio.sleep(min(.25,remaining))
        store.ensure_transcript(run_id)
        r = store.get(run_id,with_packets=include_packet,with_answers=True)
        if not include_packet: r.pop('packet',None)
        return {**r,'latest_event':store.compact(run_id)['latest_event'],**wake.info(store, run_id),**extra}

    @mcp.tool()
    async def codex_wait(ctx: Context, run_id: str) -> dict:
        """Wait for the original job in ONE tool call, without repeated model turns. If the host disconnects, look up the same ID instead of redispatching."""
        ticks = 0
        while store.state(run_id) not in ATTENTION:
            await asyncio.sleep(.5)
            ticks += 1
            if ticks % 20 == 0:
                await ctx.report_progress(progress=ticks/2, message=store.compact(run_id)['latest_event'])
        return await codex_status(run_id)

    @mcp.tool()
    def codex_room_status(room_id: str) -> dict:
        """See all jobs, dependencies, recent public messages, progress and handoffs in one room."""
        return store.board(room_id)

    @mcp.tool()
    def codex_feedback(run_id: str, body: str) -> dict:
        """Register feedback. Pending is not received: pass its feedback_id on a follow-up dispatch in the same room."""
        return store.post_feedback(run_id,body)

    @mcp.tool()
    def codex_note(room_id: str, body: str) -> dict:
        """Save shared context for future jobs in the room (not a live interrupt)."""
        return store.note(room_id,'codex',body)

    @mcp.tool()
    def codex_help_requests(room_id: str, include_closed: bool = False) -> dict:
        """Find scoped requests for Gemini assistance, including claims after reconnect."""
        return {'requests':store.backend_requests(room_id,include_closed)}

    @mcp.tool()
    def codex_claim_help(request_id: str, owner: str) -> dict:
        """Claim once with a stable conversation owner. Do not duplicate work if claimed_now is false."""
        return store.claim_backend(request_id,owner)

    @mcp.tool()
    def codex_release_help(request_id: str, owner: str) -> dict:
        """Return an unassigned claim only after confirming no worker was started."""
        return store.release_backend_claim(request_id,owner)

    @mcp.tool()
    def codex_attach_help(request_id: str, owner: str, worker_id: str) -> dict:
        """Record the real worker identity. If handling directly use the actual parent's own owner ID, not a fabricated child."""
        return store.attach_backend(request_id,owner,worker_id)

    @mcp.tool()
    def codex_complete_help(request_id: str, owner: str, receipt: dict, verification: list[str] | None = None) -> dict:
        """Return summary, changed_files, checks, remaining and independent verification; resumes the original Codex job."""
        return store.complete_backend(request_id,owner,receipt,verification or [])

    @mcp.tool()
    def codex_record_artifact(run_id: str, path: str, checks: list[str], remaining: list[str] | None = None, expected_sha256: str | None = None) -> dict:
        """Record the parent's independent checks of a workspace file; does not mark a run successful."""
        return record_artifact(store,run_id,path,checks,remaining or [],expected_sha256)

    @mcp.tool()
    def codex_cancel(run_id: str) -> dict:
        """Cancel this job only. Wait for cancelled with codex_status; existing edits are not rolled back."""
        return store.cancel(run_id)

    return mcp


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--workspace',type=Path,help='Optional fallback when no project is supplied')
    p.add_argument('--codex',required=True)
    p.add_argument('--data-dir',type=Path)
    p.add_argument('--sandbox',choices=('read-only','workspace-write'),default='read-only')
    args = p.parse_args()
    make_mcp(args.workspace,args.codex,args.sandbox,data_dir=args.data_dir).run(transport='stdio')

