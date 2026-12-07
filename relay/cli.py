"""Adapters for the two public CLI protocols. No shell; the context travels only over stdin."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from .contract import BRIEFING, dump


class RunError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


LOGIN = {"claude": "在自己的终端运行 claude auth login，再重新派单。", "antigravity": "在自己的终端运行 agy，完成首次登录，再重新派单。"}


def executable(agent):
    name = "claude" if agent == "claude" else "agy"
    override = os.environ.get("RELAY_" + name.upper() + "_BIN")
    if override:
        p = Path(override).expanduser()
        if p.is_absolute() and p.is_file() and (os.name != "nt" or p.suffix.lower() == ".exe"):
            return [str(p)]
        raise RunError("not_installed", f"RELAY_{name.upper()}_BIN 需要指向 CLI 可执行文件的绝对路径。")
    if os.name == "nt":
        home = Path.home()
        local = Path(os.getenv("LOCALAPPDATA", home / "AppData/Local"))
        pkg = Path(os.getenv("APPDATA", home / "AppData/Roaming")) / "npm/node_modules/@anthropic-ai/claude-code"
        paths = [shutil.which(name + ".exe"), home / f".local/bin/{name}.exe", local / f"Microsoft/WinGet/Links/{name}.exe"]
        if agent == "claude":
            paths.append(pkg / "bin/claude.exe")
        else:
            paths.extend([local / "agy/bin/agy.exe", home / ".antigravity/antigravity-cli/bin/agy.exe", home / ".gemini/antigravity-cli/bin/agy.exe"])
        for p in paths:
            if p and Path(p).is_file():
                return [str(Path(p).absolute())]
        if agent == "claude" and (pkg / "cli.js").is_file() and (node := shutil.which("node.exe")):
            return [node, str(pkg / "cli.js")]
    elif path := shutil.which(name):
        return [path]
    raise RunError("not_installed", f"找不到 {name}。请安装对应官方 CLI，或为 MCP 设置 RELAY_{name.upper()}_BIN。")


def doctor(agent):
    try:
        cmd = executable(agent)
    except RunError as e:
        return {"installed": False, "auth": "unknown", "detail": str(e)}
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    def probe(args):
        return subprocess.run(cmd + args, stdin=subprocess.DEVNULL, capture_output=True, timeout=6, **flags)
    result = {"installed": True, "path": cmd[-1], "auth": "unknown", "login": LOGIN[agent]}
    try:
        version = probe(["--version"])
        if version.returncode == 0:
            result["version"] = version.stdout.decode("utf-8", "replace").strip()[:160]
        if agent == "claude":
            auth = json.loads(probe(["auth", "status", "--json"]).stdout)
            if isinstance(auth.get("loggedIn"), bool):
                result["auth"] = "logged_in" if auth["loggedIn"] else "not_logged_in"
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass  # No model call or credential-file inspection just to infer readiness.
    return result


def invocation(agent, packet, demo=False):
    prompt = BRIEFING + dump(packet)
    if demo:
        cmd = [sys.executable, "-B", "-u", str(Path(__file__).with_name("demo_cli.py")), agent]
    else:
        cmd = executable(agent)
    for flag,key in [("--model","requested_model"),("--effort","reasoning_effort")]:
        if packet.get(key): cmd.extend([flag,packet[key]])
    if agent == "claude":
        return cmd + ["-p", "--verbose", "--output-format", "stream-json", "--permission-mode", "default", "--strict-mcp-config"], prompt.encode("utf-8")
    return cmd + ["--input-format", "stream-json", "--output-format", "stream-json"], (dump({"event":"user", "message":{"content":prompt}}) + "\n").encode("utf-8")


def child_env(agent, *, demo=False):
    # Launch agy directly (stream-json needs intact pipes), not via a shell hook.
    proxy = os.environ.get("RELAY_AGY_PROXY") if agent == "antigravity" and not demo else None
    if not proxy:
        return None  # Preserve normal environment inheritance.
    env = os.environ.copy()
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env[name] = proxy
    env["NODE_USE_ENV_PROXY"] = "1"
    bypass = env.get("no_proxy", env.get("NO_PROXY", "localhost,127.0.0.1,::1,127.0.0.0/8,10.0.0.0/8,192.168.0.0/16,172.16.0.0/12,*.local"))
    env["NO_PROXY"] = env["no_proxy"] = bypass
    return env


def diagnostic(agent, message, fallback="cli_error"):
    message = str(message or "").strip()
    if agent == "antigravity" and "user location is not supported for the api use" in message.lower():
        return RunError("unsupported_location", "Antigravity 服务拒绝了本次请求：User location is not supported for the API use。请核对服务可用地区及实际网络出口。")
    if re.search(r'not logged in|please (?:run .?/?login|log in|sign in)|not authenticated|authentication (?:is )?required|unauthenticated|invalid api key|missing credentials|401\b|未登录', message, re.I):
        return RunError("needs_login", LOGIN[agent])
    # Keep useful CLI errors, not auth URLs, bearer tokens or full terminal dumps.
    message = re.sub(r'https?://\S+|(?:Bearer\s+|sk-)[A-Za-z0-9_./+=-]+', '[已省略]', message, flags=re.I)
    if re.search(r'unknown (?:option|flag)|flag provided but not defined|unrecognized arguments', message, re.I):
        return RunError("cli_version", "这版 CLI 不支持所需参数；请更新官方 CLI。" + message[:400])
    return RunError(fallback, message[:900] or "CLI 未给出错误详情。")


class Events:
    def __init__(self, agent, activity, publish=None):
        self.publish = publish or (lambda kind, message: None)
        self.last_model = None
        self.public_steps = {}
        self.agent, self.activity = agent, activity
        self.answer = self.session = self.error = None
        self.announced = set()

    def once(self, key, title):
        if key not in self.announced:
            self.announced.add(key)
            self.activity(title)

    def flush_text(self, idx):
        value = ''.join(self.public_steps.pop(idx, []))
        if value: self.publish('public_text',value)

    def model(self, value):
        if isinstance(value,str) and value and self.last_model != value:
            self.last_model = value
            self.publish('model',value)

    def feed(self, obj):
        if not isinstance(obj, dict):
            return
        if self.agent == "claude":
            t = obj.get("type")
            if t == "system" and obj.get("subtype") == "init":
                self.model(obj.get("model"))
                self.once("init", "Claude Code 会话已建立")
            elif t == "assistant":
                msg = obj.get("message") or {}
                if isinstance(msg,dict): self.model(msg.get("model"))
                for item in msg.get("content", []) if isinstance(msg, dict) else []:
                    if isinstance(item,dict) and item.get("type") == "text" and isinstance(item.get("text"),str): self.publish("public_text",item["text"])
                    if isinstance(item, dict) and item.get("type") == "tool_use":
                        name = str(item.get("name", "tool"))[:90]
                        self.once((item.get("id"), name), "调用工具 · " + name)
            elif t == "result":
                self.session = obj.get("session_id")
                if obj.get("is_error") or obj.get("subtype") not in (None,"success"):
                    self.error = obj.get("result") or obj.get("errors") or obj.get("subtype") or "CLI error"
                else:
                    self.answer = obj.get("result")
        else:
            t = obj.get("event")
            if t == "error":
                self.error = obj.get("error") or obj.get("message") or "Antigravity CLI error"
            elif t == "init":
                meta = obj.get("init") or {}
                self.model(meta.get("model") or obj.get("model"))
                self.once("init", "Antigravity CLI 会话已建立")
            elif t == "step_update":
                step = obj.get("step_update") or {}
                if step.get("step_type") == "agent_response":
                    idx = step.get('step_index')
                    chunk = step.get('text_delta')
                    if isinstance(chunk,str): self.public_steps.setdefault(idx,[]).append(chunk)
                    if step.get('state') == 'DONE': self.flush_text(idx)
                if step.get("step_type") == "tool":
                    name = str(step.get("tool_name") or (step.get("tool_info") or {}).get("name") or "tool")[:90]
                    self.once((step.get("step_index"),name), "调用工具 · " + name)
            elif t == "result":
                for idx in list(self.public_steps): self.flush_text(idx)
                res = obj.get("result") or {}
                self.model(res.get("model"))
                self.session = res.get("conversation_id")
                if res.get("status") != "SUCCESS":
                    self.error = res.get("error") or res.get("status") or "CLI error"
                else:
                    self.answer = res.get("response")


def windows_job(pid):
    import win32api, win32job
    job = win32job.CreateJobObject(None, "")
    try:
        info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        with contextlib.closing(win32api.OpenProcess(0x0101, False, pid)) as process:
            win32job.AssignProcessToJobObject(job, process)
        return job
    except Exception:
        job.Close()
        raise


async def invoke(run, activity, stop_reason, *, demo=False, timeout=0, publish=None, on_drain=None):
    agent, packet = run["agent"], run["packet"]
    cmd, payload = invocation(agent, packet, demo)
    options = {"creationflags":subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session":True}
    pipe = asyncio.subprocess.PIPE
    proc = await asyncio.create_subprocess_exec(*cmd, cwd=packet["workspace"], env=child_env(agent, demo=demo), stdin=pipe, stdout=pipe, stderr=pipe, limit=16*1024*1024, **options)
    job, tasks = None, []
    events, tail, other = Events(agent, activity, publish), bytearray(), ""

    async def write():
        try:
            proc.stdin.write(payload)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        else:
            if on_drain is not None:
                on_drain()
        finally:
            proc.stdin.close()

    async def read_out():
        nonlocal other
        async for line in proc.stdout:
            try:
                obj = json.loads(line)
            except (ValueError, UnicodeError):
                other = line.decode("utf-8", "replace").strip()[:400]
            else:
                events.feed(obj)

    async def read_err():
        while block := await proc.stderr.read(8192):
            tail.extend(block)
            del tail[:-8192]

    try:
        if os.name == "nt" and proc.returncode is None:
            job = windows_job(proc.pid)
        tasks = [asyncio.create_task(coro()) for coro in (write, read_out, read_err, proc.wait)]
        pending = set(tasks)
        deadline = asyncio.get_running_loop().time() + timeout if timeout else None
        while pending:
            done, pending = await asyncio.wait(pending, timeout=.3, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                t.result()
            if reason := stop_reason():
                raise RunError(reason, "调度器已停止本轮。")
            if pending and deadline is not None and asyncio.get_running_loop().time() >= deadline:
                raise RunError("timeout", f"超过本服务的 {timeout} 秒运行时限。")
        if proc.returncode or events.error:
            raise diagnostic(agent, events.error or tail.decode("utf-8", "replace") or other or f"CLI exit {proc.returncode}")
        if not isinstance(events.answer, str) or not events.answer.strip():
            raise diagnostic(agent, tail.decode("utf-8", "replace") or other or "CLI 退出但没有非空的最终 result 事件。", "no_result")
        return {"answer": events.answer.strip(), "provider_id": events.session}
    finally:
        if job is not None:
            job.Close()
        elif os.name != "nt":
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        elif proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        if proc.stdin and not proc.stdin.is_closing():
            proc.stdin.close()
        for t in tasks:
            if not t.done(): t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await proc.wait()
