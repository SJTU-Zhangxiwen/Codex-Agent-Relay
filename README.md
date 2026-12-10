# Codex-Agent-Relay

English | [简体中文](./README.zh-CN.md)

Give Claude Code (`claude`) and Gemini (`agy`) separate tasks from one Codex chat, then follow their progress and read their handoffs without opening another terminal. Agent Relay is a local MCP server and Codex plugin.

## Ask Codex from Antigravity Desktop

Open your project in Antigravity and say **“Have Codex fix this bug and run the tests.”** The installed `relay-codex` skill hands off the current project, tracks the original job, and returns the result. Ask “How is Codex doing?” to see progress; no terminal or job ID is needed in everyday use.

One-time setup from this checkout, with `agy` on PATH and a signed-in native Codex CLI:

```sh
uv run --locked python install_antigravity_codex.py --sandbox workspace-write
```

If needed, add `--codex` with the native executable's absolute path. Refresh the MCP connection after installing. Omit `--sandbox workspace-write` for a strictly read-only installation. Even with edits enabled, each job starts read-only unless dispatched for edits. The host supplies the active project via MCP roots or an explicit path, not the server's launch directory.

The reverse desk uses the same room, parallel job, feedback, receipt, transcript and progress-panel machinery as the forward desk, with a separate local ledger. `codex_wait` waits for one result without repeated model calls. For optional background wake-up in Antigravity Desktop, open the **代理进展** side panel with `open_progress_panel(room_id)`, dispatch with `wake_on_attention=true`, and call `codex_park(run_id)` as the last step before ending the turn; while the panel stays open and visible, it claims one attention event and sends a `ui/message` callback to resume the owning chat (acknowledge with `codex_status(run_id, wake_event=N)`). After a server restart, completed receipts remain accessible; interrupted work is recorded, not silently retried. Closing or hiding the side panel pauses wake delivery.

## Live progress in the current chat

After reconnecting the MCP server, open **代理进展** in the chat’s right-side content tabs (Antigravity also exposes a left-sidebar `global` entry). Opening a room or calling `open_progress_panel(room_id)` focuses that room; reopening the panel without a bound room falls back to a global overview (**全部房间**) with a top room switcher so you can inspect any room in the local ledger. While visible, the panel reads the local ledger every two seconds; no web server, external browser, model turn or liaison is needed to refresh. Browsing global or other rooms is strictly read-only and never hijacks automatic wake-ups owned by another chat. This is a thread tab, not an entry in the built-in Subagents list.

## Optional: hand waiting back to Relay (experimental)

`dispatch(..., wake_on_attention=true)` binds the originating chat; it does **not** send a foreground notification. As the last step before yielding, call `park_run(run_id)`. On `ready`, read the result now. On `parked`, end the turn without polling. The next completion, failure, block, interruption or backend request consumes the handoff and attempts one callback. Ordinary progress stays in the side panel.

One callback covers concurrent parked runs in the same chat. Reading a bound run from its origin chat also takes back responsibility: inspect `also_check`, then re-park any unfinished runs before yielding. To take over early, call `park_run(run_id, parked=false)`; delivery already in flight cannot be recalled. Park again after returning backend work if you want another callback. In the originating chat, `read_run(run_id, compact=true, wake_event=N)` acknowledges receipt, not acceptance of the work. Queued does not mean the desktop woke up. If it does not resume, read the same run manually rather than dispatching again. Live chat only; not available in demo mode.

Verified in a live Windows Codex Desktop chat: after the parent ended its turn, a real Gemini run completed and the original chat resumed and acknowledged the event without polling or another user message.

## Quick Demo (2-Step Offline Relay)

The built-in demo (`agent-relay-demo`) uses the deterministic fixture in [`relay/demo_cli.py`](relay/demo_cli.py). First-time setup runs `uv sync --locked` to install locked Python packages (network required unless cached); once synced, demo runs work offline with no model calls, sign-in, or edits to your files.

### 1. Prerequisites

- **Windows** (Windows PowerShell or PowerShell 7)
- **Codex CLI** (`codex` on `PATH` or from the Codex app)
- **`uv`** and **Python 3.11+**

### 2. Clone and register the demo server

```powershell
git clone https://github.com/SJTU-Zhangxiwen/Codex-Agent-Relay.git
cd Codex-Agent-Relay
.\Register-Codex.ps1 -Demo
```

Keep this folder in place—the MCP config points directly to its [`server.py`](server.py). Runtime files and SQLite state default to `%LOCALAPPDATA%\AgentRelay` (override with `-DataDir`).

### 3. Run the 2-step relay in a new Codex chat

Open a **new** Codex chat and paste this prompt (replace the path with the current absolute path of this repository):

> Use `agent-relay-demo` to open a room for `C:\path\to\Codex-Agent-Relay`, dispatch step 1 to `claude` ("Propose a task sorting rule"), dispatch step 2 to `antigravity` with `after` waiting on step 1 ("Review tie-breaking cases"), and keep calling `read_run` until both runs reach `done`.

### 4. Expected step-2 result

[`relay/demo_cli.py`](relay/demo_cli.py) is a Chinese fixture, so step 2's `read_run` excerpt looks like this:

```json
{
  "id": "run_<second_id>",
  "agent": "antigravity",
  "state": "done",
  "parents": ["run_<first_id>"],
  "handoff": {
    "summary": "已收到上游交接，建议补充同一时间入队的测试样例。",
    "evidence": ["run_<first_id> · 建议把任务排序与页面展示分开；先约定排序，再讨论界面。"]
  },
  "transcript_path": "<DataDir>\\demo\\transcripts\\run_<second_id>.md"
}
```

English gloss of the fixture text:
- `summary`: *"Received the upstream handoff; recommend adding test cases for tasks enqueued at the same timestamp."*
- `evidence`: *"`run_<first_id>` · Recommend separating task ordering from UI display; agree on ordering first, then discuss the interface."*

It worked once both runs reach `done`, step 2 cites step 1 in `evidence`, and transcripts appear under `<DataDir>\demo\transcripts\`.

### Antigravity Manager and the CLI

Relay runs `agy` directly, not the Manager GUI or its interactive shell hook. If your supported network requires an existing HTTP(S) proxy, set `RELAY_AGY_PROXY` in the MCP server environment to its approved URL and restart Relay. It overrides the child’s HTTP(S) proxy variables for live `agy` runs only. Otherwise leave it unset. `unsupported_location` is a service response, not a missing CLI; installing Manager does not change service availability.

## macOS installation

```sh
uv run --no-project --python 3.11 python install_relay.py
```

Requires `uv` and a Codex CLI with `plugin marketplace add` and `plugin add`. Run this from the repository root and keep the checkout in place. The private Python runtime, catalog and ledger default to `~/Library/Application Support/AgentRelay`. In a new Codex chat, call `check_agents`; sign in to the provider CLI separately before a live dispatch. Fresh install, MCP startup and reinstall with ledger preservation passed on [macOS 15 / Apple Silicon with Codex CLI 0.174.0](https://github.com/SJTU-Zhangxiwen/Codex-Agent-Relay/actions/runs/47762259793). This does not verify Intel Macs, desktop wake-up or provider authentication.

## Live Install & Sign-In (Windows)

1. Sign in locally in your terminal: `claude auth login` (Claude Code) and `agy` (Antigravity / Gemini CLI).
2. From the repository root, install the Codex plugin (MCP server + bundled skill):
   ```powershell
   .\Install-Relay.ps1
   ```
   (Or run `.\Register-Codex.ps1` to register only the `agent-relay` MCP server, with optional `-ClaudeBin` / `-AgyBin`.)
3. Check local readiness without calling models or triggering login:
   ```powershell
   & "$env:LOCALAPPDATA\AgentRelay\runtime\Scripts\python.exe" -B server.py --doctor
   ```
   `--doctor` prints per-CLI status (`installed`, version, and Claude `auth: "logged_in"`) without a `mode` field. Call `check_agents` in a **new** Codex chat to also confirm `"mode": "live"`. Live mode never falls back to demo fixtures.

## Everyday Usage

- **Parallel & chained runs**: Relay sets no concurrency cap by default for either Antigravity (`agy`) or Claude (`claude`); per-turn timeout is unlimited by default. Set `after` only when a step strictly requires a successful upstream receipt.
- **Transcripts & status**: Every run writes a rebuildable Markdown transcript at `transcript_path` (`<DataDir>\<live|demo>\transcripts\<run_id>.md`); open it in Codex or check compact status.
- **Tracked feedback & notes**: Queue work-order feedback for the next turn without interrupting a running CLI; room notes inject shared background at run start.
- **Backend handoff loop**: An Antigravity run can pause in `waiting_backend` so parent Codex handles out-of-scope backend work, verifies it, and resumes the same `run_id` (test offline with `[demo:backend]`).
- **Clear boundaries**: Direct dispatch is the default (native sidebar tracking is opt-in via [`examples/gemini_liaison.toml`](examples/gemini_liaison.toml)); cancelling stops the CLI process tree without rolling back workspace files.

## Reference, Tests & License

- **MCP tools & CLI flags**: See [`server.py`](server.py) (`--demo`, `--doctor`, `--gemini-workers`, `--claude-workers`, `--timeout`, `--data-dir`). Worker counts are optional per-provider caps; `0` means unlimited.
- **Offline tests**: Browse [`tests/`](tests/) or run the `unittest` suite after dependencies are synced (no model calls; host-integration tests need the relevant local tools):
  ```powershell
  & "$env:LOCALAPPDATA\AgentRelay\runtime\Scripts\python.exe" -B -m unittest discover -s tests -v
  ```
- **Issues & License**: Report issues on [GitHub Issues](https://github.com/SJTU-Zhangxiwen/Codex-Agent-Relay/issues) (keep local transcripts and personal paths private). License: [MIT](LICENSE) · [简体中文](./README.zh-CN.md)
