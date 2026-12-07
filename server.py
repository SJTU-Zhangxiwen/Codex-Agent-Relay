"""Entry point. Live or offline-demo MCP stdio server."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import Context
from relay import panel, wake
from pydantic import BaseModel, Field

from relay.artifacts import record_artifact as register_artifact
from relay.cli import doctor
from relay.scheduler import Scheduler
from relay.store import AGENTS, TERMINAL, Store


class Assignment(BaseModel):
    """Extra delegation details. The goal is dispatch.task and the reference paths are dispatch.refs."""
    context: str = ''
    scope: list[str] = Field(default_factory=list, description='Owned files or areas of work')
    out_of_scope: list[str] = Field(default_factory=list)
    deliverables: list[str] = Field(default_factory=list)
    acceptance: list[str] = Field(default_factory=list, description='Concrete ways to verify completion')


class Receipt(BaseModel):
    summary: str
    changed_files: list[str] = Field(default_factory=list)
    checks: list[str] = Field(default_factory=list)
    remaining: list[str] = Field(default_factory=list)


def make_mcp(store, demo=False):
    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP("agent-relay", log_level="WARNING", instructions=(
        "Local subagent dispatch desk. Open a room for the chosen project. "
        "Use dispatch for each subtask, in parallel when independent; set after only for a required successful upstream receipt. "
        "Each dispatch is a fresh CLI process. For a verified artifact, pass refs, version and checks in assignment.context without after. Use post_feedback for tracked work-order feedback; use dispatch(feedback_ids=...) to carry it into a new run. "
        "read_run returns immediately at waiting_backend, which is NOT completion. Act on the request in the same parent chat. "
        "Inspect backend_requests, review the suggested scope against the user's goal, then claim_backend with a stable parent-chat owner. "
        "When the user authorizes delegation and claimed_now=true, use the host's native spawn_agent with the returned prompt. "
        "Immediately call attach_backend with the real child ID; registration is not itself a spawn. "
        "On retry inspect the recorded owner/child and any prior host dispatch, never launch a duplicate blindly. "
        "Wait for the child, independently verify the delivered files/behavior, then complete_backend with the receipt and your verification. "
        "Keep reading the original run_id until final handoff; a different CLI process resumes from the recorded checkpoint. "
        "If no host child tool is available, report pending instead of claiming a child ran. For cancelled requests also stop any bound native child. "
        "Dispatch directly by default. Open transcript_path in the native Codex file pane. Use read_run(compact=true) to follow a run. For live progress open the thread panel with open_progress_panel(room_id). Bind a real native liaison only if the user explicitly wants the built-in subagent list. Demo mode uses fixtures, not models."))

    panel.register(mcp, store)

    @mcp.tool()
    def check_agents() -> dict[str, Any]:
        """Check executable versions and locally available auth status. Does not contact a model or start login."""
        return {"mode":"demo" if demo else "live", **{a:doctor(a) for a in AGENTS}}

    @mcp.tool()
    def open_room(ctx: Context, workspace: str, goal: str, brief: str = "") -> dict[str, Any]:
        """Open a task room. workspace is the absolute project directory used as cwd for both CLIs. brief is shared background."""
        return store.room(workspace, goal, brief, panel_session=panel.session_key(ctx))

    @mcp.tool()
    def list_rooms() -> dict[str, Any]:
        """Find persisted rooms, including those from earlier MCP sessions, most recent first."""
        return {"rooms":store.rooms()}

    @mcp.tool()
    def dispatch(ctx: Context, room_id: str, agent: Literal["claude", "antigravity"], task: str, after: list[str] | None = None, refs: list[str] | None = None, assignment: Assignment | None = None, model: str | None = None, effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None, feedback_ids: list[str] | None = None, timeout_seconds: Annotated[int, Field(ge=0, strict=True)] | None = None, wake_on_attention: bool = False) -> dict[str, Any]:
        """Return a run ID immediately. after lists same-room parent run IDs: require their successful receipts, then inject those receipts. For a verified file use refs + version/checks without after. feedback_ids forwards feedback to this run atomically at creation. Independent work orders can overlap, with no Relay concurrency cap by default for either CLI. refs are project path hints. timeout_seconds overrides the service per CLI turn: 0 = unlimited; omitted = service default (normally unlimited). Optional model and effort are passed to the CLI. Returns absolute transcript_path; open it in Codex. Set wake_on_attention=true to bind this chat for an optional callback. No message is sent until park_run hands off waiting. The native liaison is opt-in."""
        thread = wake.origin(ctx) if wake_on_attention else None
        if wake_on_attention and (demo or not thread or not wake.cli_path()):
            raise ValueError("主动唤醒需要真实聊天 threadId 和可执行 Codex CLI，demo 不发消息。未派单。")
        result = store.dispatch(room_id, agent, task, after or (), refs or (), assignment.model_dump() if assignment else None, model=model, effort=effort, feedback_ids=feedback_ids or (), timeout_seconds=timeout_seconds, wake_thread=thread)
        return {**result, **({"wake": {"status":"foreground", "parked":False}} if thread else {})}

    @mcp.tool()
    def park_run(ctx: Context, run_id: str, parked: bool = True) -> dict[str, Any]:
        """Call as the last step before ending the turn when waiting on this bound run. 'ready': read now, no new wake needed. 'parked': end the turn; one attention event can queue a short callback. Pass parked=false when resuming foreground work. Already sent messages cannot be recalled. After backend handoff, park again only if yielding."""
        if parked and not wake.cli_path():
            raise ValueError("当前无可用的 Codex CLI；本轮不要交棒，请在前台查原工单。")
        return wake.park(store, run_id, wake.origin(ctx), parked)

    @mcp.tool()
    def backend_requests(room_id: str, include_closed: bool = False) -> dict[str, Any]:
        """List requests in this room for the parent Codex, including claimed/assigned work after a restart. A pending request has no worker."""
        return {'requests':store.backend_requests(room_id, include_closed)}

    @mcp.tool()
    def claim_backend(request_id: str, owner: str) -> dict[str, Any]:
        """Reserve the request and get a ready-to-dispatch prompt; owner is a stable parent chat identifier. Only the new claimant gets claimed_now=true. Does NOT launch a worker."""
        return store.claim_backend(request_id,owner)

    @mcp.tool()
    def release_backend_claim(request_id: str, owner: str) -> dict[str, Any]:
        """Return an unbound claim to pending ONLY after the parent reconciles its host history and confirms no child was launched. Cannot release assigned work."""
        return store.release_backend_claim(request_id,owner)

    @mcp.tool()
    def attach_backend(request_id: str, owner: str, worker_id: str) -> dict[str, Any]:
        """After native spawn succeeds record its real worker ID. Identical retries are safe. A conflicting ID or a cancelled request will not bind; stop an orphaned worker."""
        return store.attach_backend(request_id,owner,worker_id)

    @mcp.tool()
    def complete_backend(request_id: str, owner: str, receipt: Receipt, verification: list[str] | None = None) -> dict[str, Any]:
        """Deliver the child's receipt plus the parent's independent checks. This queues only its originating Gemini run, preserving the ID. Retrying an identical receipt is safe."""
        return store.complete_backend(request_id,owner,receipt.model_dump(),verification or [])

    @mcp.tool()
    def record_artifact(run_id: str, path: str, checks: list[str], remaining: list[str] | None = None, expected_sha256: str | None = None) -> dict[str, Any]:
        """Record the parent's own verification of a workspace file. Supply the digest of the bytes checked if the file could change. Does not mark the run successful or run the checks."""
        return register_artifact(store, run_id, path, checks, remaining or [], expected_sha256=expected_sha256)

    @mcp.tool()
    def post_feedback(run_id: str, body: str) -> dict[str, Any]:
        """Record a work-order-specific instruction for the next input packet, not a live interruption. Track its actual sending and explicit response via read_run."""
        return store.post_feedback(run_id, body)

    @mcp.tool()
    def forward_feedback(feedback_id: str, run_id: str) -> dict[str, Any]:
        """Route feedback to an existing follow-up in the same room. For a new follow-up use dispatch(feedback_ids=[...]) so routing precedes claim."""
        return store.forward_feedback(feedback_id, run_id)

    @mcp.tool()
    def post_note(room_id: str, body: str, recipient: Literal["all", "claude", "antigravity"] = "all") -> dict[str, Any]:
        """Pin a short note. The latest 12 matching notes are delivered at the start of each matching run, not into an already running CLI."""
        return store.note(room_id, recipient, body)

    @mcp.tool()
    def room_status(room_id: str) -> dict[str, Any]:
        """Read the room board: assignments, dependencies, errors, handoffs, recent activity and notes."""
        return store.board(room_id)

    @mcp.tool()
    async def read_run(ctx: Context, run_id: str, wait_seconds: float = 0, include_packet: bool = False, include_answer: bool = False, compact: bool = False, wake_event: int | None = None) -> dict[str, Any]:
        """Read state/result. Wait up to 25 seconds, returning early at waiting_backend for the parent to act. Pass wake_event only when handling the corresponding callback in the origin chat. Reading a bound run in its origin chat takes back foreground responsibility; check also_check and re-park unfinished runs before yielding again. compact=true returns a small status with the model and transcript_path; include_packet or include_answer explicitly overrides compact."""
        thread = wake.origin(ctx)
        siblings = (wake.ack(store, run_id, wake_event, thread) if wake_event is not None
                    else [key for key in wake.foreground(store, run_id, thread) if key != run_id])
        extra = {"also_check": siblings} if siblings else {}
        end = time.monotonic() + min(25, max(0, wait_seconds))
        while store.state(run_id) not in TERMINAL | {'waiting_backend'} and time.monotonic() < end:
            await asyncio.sleep(min(.25,max(0,end-time.monotonic())))
        store.ensure_transcript(run_id)
        if compact and not (include_packet or include_answer): return {**store.compact(run_id), **wake.info(store,run_id), **extra}
        r = store.get(run_id, with_packets=include_packet, with_answers=include_answer)
        r.update(wake.info(store,run_id))
        r.update(extra)
        if not include_packet: r.pop("packet")
        if not include_answer: r.pop("answer")
        return r

    @mcp.tool()
    def cancel_run(run_id: str) -> dict[str, Any]:
        """Cancel queued, running or waiting work. The parent must stop any native workers_to_stop. Does not roll back project files."""
        return store.cancel(run_id)

    @mcp.tool()
    def bind_liaison(run_id: str, native_id: str, nickname: str | None = None, model: str | None = None) -> dict[str, Any]:
        """Record an existing native liaison identity. Does not spawn an agent, start a model, or claim a backend request."""
        return store.bind_liaison(run_id,native_id,nickname,model)

    return mcp


def main():
    arg = argparse.ArgumentParser(description=__doc__)
    default = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_STATE_HOME") or (Path.home()/".local/state")) / "AgentRelay"
    arg.add_argument("--data-dir", type=Path, default=default)
    arg.add_argument("--demo", action="store_true", help="simulate both CLIs, with isolated state")
    arg.add_argument("--doctor", action="store_true", help="print a local readiness report and exit")
    for flag in ("--gemini-workers", "--claude-workers"):
        arg.add_argument(flag, type=int, default=0, help="optional provider concurrency cap (0 = unlimited, the default)")
    arg.add_argument("--timeout", type=int, default=0, help="default CLI turn deadline in seconds (0 = unlimited, the default)")
    args = arg.parse_args()
    if args.doctor:
        print(json.dumps({a:doctor(a) for a in AGENTS}, ensure_ascii=True, indent=2))
        return
    if args.timeout < 0: arg.error("--timeout must be nonnegative")
    if min(args.gemini_workers, args.claude_workers) < 0: arg.error("worker counts must be nonnegative")
    store = Store(args.data_dir / ("demo" if args.demo else "live"))
    scheduler = Scheduler(store, demo=args.demo, timeout=args.timeout, gemini_workers=args.gemini_workers, claude_workers=args.claude_workers)
    try:
        mcp = make_mcp(store, args.demo)
        scheduler.start()
        mcp.run(transport="stdio")
    except KeyboardInterrupt:
        pass
    finally:
        scheduler.close()


if __name__ == "__main__":
    main()
