"""Pure-Python Markdown renderer for Agent Relay public run transcripts."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import re
from typing import Any

__all__ = ["render"]

_TICKS = re.compile(r"`+")
_RUN_STATES = {"queued": "排队中", "running": "运行中", "cancelling": "取消中", "waiting_backend": "等待后端",
               "done": "已完成", "failed": "失败", "blocked": "阻塞", "cancelled": "已取消", "interrupted": "已中断"}
_BACKEND_STATES = {"pending": "待认领", "claimed": "已认领", "assigned": "已派后端子代理", "attached": "已派后端子代理",
                   "resolved": "已解决", "completed": "已完成", "done": "已完成", "cancelled": "已取消", "failed": "失败"}
_AGENTS = {"antigravity": "Antigravity", "claude": "Claude Code", "codex": "Codex CLI"}
_EVENT_KINDS = {"activity": "工具进度", "model": "模型事件", "state": "状态变化", "status": "状态变化", "error": "错误事件"}
_KNOWN_RUN = {"id", "state", "agent", "turn", "requested_model", "reported_model", "reasoning_effort", "provider_id",
              "liaison", "room", "room_id", "workspace", "after", "created", "started", "ended", "error_code",
              "artifacts", "feedback", "error", "task", "refs", "assignment", "packet", "handoff", "answer", "backend_requests"}
_KNOWN_REQ = {"turn", "id", "request_id", "state", "owner", "worker_id",
              "input_packet", "raw_answer", "spec", "checkpoint", "receipt", "verification"}
_REQ_BLOCKS = (("input_packet", "实际输入（`input_packet`）", True), ("raw_answer", "原始答复（`raw_answer`）", False),
               ("spec", "后端需求（`spec`）", True), ("checkpoint", "本轮暂存进度（`checkpoint`）", True),
               ("receipt", "后端回执（`receipt`）", True), ("verification", "父 Codex 核验（`verification`）", True))


def _has(v: Any) -> bool:
    return bool(v.strip()) if isinstance(v, str) else (bool(v) if isinstance(v, (list, dict, tuple, set)) else v is not None)


def _code(v: Any) -> str:
    s = str(v).replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ")
    if not s:
        return "``"
    d = "`" * (max((m.end() - m.start() for m in _TICKS.finditer(s)), default=0) + 1)
    p = " " if s[0] == "`" or s[-1] == "`" or ((s[0] == " " or s[-1] == " ") and s.strip()) else ""
    return f"{d}{p}{s}{p}{d}"


def _json_obj(s: str) -> dict | list | None:
    try:
        obj = json.loads(s) if s[:1] in "{[" else None
    except (ValueError, TypeError):
        obj = None
    return obj if isinstance(obj, (dict, list)) else None


def _fence(v: Any, lang: str = "", pretty: bool = False) -> str:
    if isinstance(v, (dict, list)):
        body, lang = json.dumps(v, ensure_ascii=False, indent=2, default=str), lang or "json"
    else:
        body = str(v).replace("\r\n", "\n").replace("\r", "\n")
        if (obj := _json_obj(body.strip())) is not None:
            lang, body = lang or "json", (json.dumps(obj, ensure_ascii=False, indent=2) if pretty else body)
        lang = lang or "text"
    body = body.rstrip("\n")
    d = "`" * max(3, max((m.end() - m.start() for m in _TICKS.finditer(body)), default=0) + 1)
    safe = re.sub(r"[^A-Za-z0-9_-]+", "", lang)
    return f"{d}{safe}\n{body}\n{d}" if body else f"{d}{safe}\n{d}"


def _key(v: Any) -> str | None:
    if not _has(v):
        return None
    if isinstance(v, str):
        s = v.replace("\r\n", "\n").replace("\r", "\n").strip()
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str) if (obj := _json_obj(s)) is not None else s
    return json.dumps(v, ensure_ascii=False, sort_keys=True, default=str)


def _ts(v: Any) -> str | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        try:
            return datetime.fromtimestamp(v, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        except (OverflowError, OSError, ValueError):
            return str(v)
    return str(v).replace("\r\n", "\n").replace("\r", "\n").strip() or None


def _label(v: Any, mapping: dict[str, str], empty: str = "未知", lower: bool = False) -> str:
    if not _has(v):
        return empty
    raw = str(v).strip()
    return f"{zh} ({_code(raw)})" if (zh := mapping.get(raw.lower() if lower else raw)) else _code(raw)


def render(view: dict) -> str:
    """Render an Agent Relay run view dict into a concise Chinese Markdown transcript."""
    safe = view if isinstance(view, dict) else {}
    run = safe.get("run") if isinstance(safe.get("run"), dict) else {}
    events = [e for e in safe.get("events", []) if isinstance(e, dict)] if isinstance(safe.get("events"), list) else []
    raw_reqs = run.get("backend_requests") if isinstance(run.get("backend_requests"), list) else safe.get("backend_requests")
    reqs = [r for r in raw_reqs if isinstance(r, dict)] if isinstance(raw_reqs, list) else []
    opt = lambda v, e: _code(v) if _has(v) else e
    jcode = lambda d: _code(json.dumps(d, ensure_ascii=False, default=str))

    liaison = run.get("liaison")
    if isinstance(liaison, dict) and any(_has(v) for v in liaison.values()):
        lx = {k: v for k, v in liaison.items() if k not in {"native_id", "nickname", "model"} and _has(v)}
        l_txt = f"{opt(liaison.get('nickname'), '未命名')}（`native_id`: {opt(liaison.get('native_id'), '未记录')}" + (f"；其他 {jcode(lx)}" if lx else "") + "）"
        l_mod = opt(liaison.get("model"), "未指定 / 未报告")
    else:
        l_txt, l_mod = (_code(liaison), "未报告") if _has(liaison) else ("未启用（默认父对话直派）", "无（未启用联络员）")

    room_val = run.get("room") if _has(run.get("room")) else (run.get("room_id") if _has(run.get("room_id")) else safe.get("room"))
    room_obj = room_val if isinstance(room_val, dict) else (safe.get("room") if isinstance(safe.get("room"), dict) else None)
    rid = (room_val.get("id") if _has(room_val.get("id")) else room_val.get("room_id")) if isinstance(room_val, dict) else room_val
    room_txt = _code(rid) if _has(rid) else (jcode(room_val) if isinstance(room_val, dict) and _has(room_val) else "未指定")
    times = " / ".join(f"{l} {opt(_ts(run.get(k)), e)}" for l, k, e in (("创建", "created", "—"), ("开始", "started", "未开始"), ("结束", "ended", "未结束")))
    meta = [
        f"- **状态**：{_label(run.get('state'), _RUN_STATES)} ｜ **执行者**：{_label(run.get('agent'), _AGENTS, '未指定', True)}" + (f" ｜ **轮次**：{_code(run['turn'])}" if _has(run.get("turn")) else ""),
        f"- **模型**：请求 {opt(run.get('requested_model'), '未指定')} ｜ CLI 实报 {opt(run.get('reported_model'), '未报告')} ｜ 联络员 {l_mod}",
        f"- **推理强度**：{opt(run.get('reasoning_effort'), '未指定')} ｜ **任务室**：{room_txt}",
        f"- **外部 CLI 会话（`provider_id`）**：{opt(run.get('provider_id'), '未记录')} ｜ **原生联络员（`native_id`）**：{l_txt}",
        f"- **时间**：{times}",
        *([] if not _has(run.get("workspace")) else [f"- **工作目录**：{_code(run['workspace'])}"]),
        *([] if not _has(run.get("after")) else [f"- **前序依赖（`after`）**：{'、'.join(_code(x) for x in run['after']) if isinstance(run['after'], list) else _code(run['after'])}"]),
    ]
    packet = run.get('packet') or {}
    if isinstance(packet, dict) and 'turn_timeout_seconds' in packet:
        limit = packet['turn_timeout_seconds']
        meta.append(f"- **本轮时限**：{str(limit) + ' 秒' if limit else '不限时'} ｜ **本轮开始**：{_ts(packet.get('turn_started_at'))}")
    out = [f"# 工单实录：{opt(run.get('id'), '未命名工单')}", "\n".join(meta)]
    if _has(run.get("error_code")) or _has(run.get("error")):
        out.append("\n\n".join(["## 错误信息", *([f"- **错误码**：{_code(run['error_code'])}"] if _has(run.get("error_code")) else []), *([_fence(run["error"])] if _has(run.get("error")) else [])]))
    if run.get("artifacts"):
        parts = ["## 已核验产物（独立于工单成败）"]
        for a in run["artifacts"]:
            parts.extend([f"**文件** {_code(a['path'])} · SHA-256 {_code(a['sha256'])}",
                          "已核验：" + "；".join(map(_code, a['checks'])),
                          "剩余：" + ("；".join(map(_code, a['remaining'])) or "未列出")])
        out.append("\n\n".join(parts))
    if run.get("feedback"):
        labels = {"pending":"已记下，尚未发出", "packed":"已装包，尚无发出记录", "delivered":"已发出，未见明确回应",
                  "responded":"回执已明确回应", "forwarded":"已转交"}
        parts = ["## 追加反馈"]
        for f in run["feedback"]:
            parts.extend([f"**{labels[f['state']]}** · {_code(f['feedback_id'])}", _fence(f['body'])])
            if f.get('origin_run_id') != run.get('id'):
                parts.append("最初登记于 " + _code(f['origin_run_id']))
            if f.get('delivered_at'):
                parts.append(f"实际写入：{_code(f['run_id'])} 第 {f['turn']} 轮 · {_ts(f['delivered_at'])}")
            if f.get('response'):
                parts.extend(["回执原话：", _fence(f['response'])])
            if f.get('forwarded_to_run_id'):
                parts.append("续单：" + _code(f['forwarded_to_run_id']))
        out.append("\n\n".join(parts))
    out.append("\n\n".join(["## 任务", _fence(run["task"]) if _has(run.get("task")) else "（未提供任务描述）",
                            *([] if not _has(run.get("refs")) else [f"- **参考线索（`refs`）**：{'、'.join(_code(x) for x in run['refs']) if isinstance(run['refs'], list) else _code(run['refs'])}"]),
                            *([] if not _has(run.get("assignment")) else ["### 委派范围（`assignment`）", _fence(run["assignment"], pretty=True)])]))

    r_ans, r_pkt, r_chk, rb = {}, {}, {}, ["## 多轮输入与后端回执"] + (["当前处于等待后端状态，暂未附带后端请求明细。"] if not reqs else [])
    for idx, req in enumerate(reqs, 1):
        tr = str(req["turn"]).strip() if _has(req.get("turn")) else str(idx)
        tl = tr if tr.isdigit() else _code(tr)
        for f, d, lbl in (("raw_answer", r_ans, f"第 {tl} 轮原始答复"), ("input_packet", r_pkt, f"第 {tl} 轮实际输入"), ("checkpoint", r_chk, f"第 {tl} 轮暂存进度")):
            if (k := _key(req.get(f))) and k not in d:
                d[k] = lbl
        rid_r = req.get("id") if _has(req.get("id")) else req.get("request_id")
        owner = f" ｜ **认领方**：{_code(req['owner'])}" if _has(req.get("owner")) else ""
        rb.extend([f"### 第 {tl} 轮" + (f"（{_code(rid_r)}）" if _has(rid_r) else ""),
                   f"- **后端状态**：{_label(req.get('state'), _BACKEND_STATES)} ｜ **后端子代理**：{opt(req.get('worker_id'), '未绑定')}{owner}",
                   *(p for k, title, pr in _REQ_BLOCKS if _has(req.get(k)) for p in (f"#### {title}", _fence(req[k], pretty=pr)))])
        if (rx := {k: v for k, v in req.items() if k not in _KNOWN_REQ and _has(v)}):
            rb.extend(["#### 本轮其他字段", _fence(rx, "json")])

    ans_key = _key(run.get("answer"))
    ans_dup = r_ans.get(ans_key) if ans_key else None
    pub_dup = {k: f"下方《多轮输入与后端回执 · {v}》" for k, v in r_ans.items()} | ({ans_key: "下方《本轮输入与最终答复 · 原始最终答复》"} if ans_key and not ans_dup else {})

    ev_parts, plines, pub_i = ["## 公开回复与工具进度", "### 公开回复"], [], 0
    for ev in events:
        kind, t, msg = str(ev.get("kind") or "").strip(), _ts(ev.get("at")), ev.get("message")
        ex = {k: v for k, v in ev.items() if k not in {"id", "at", "kind", "message"} and _has(v)}
        ids = [*([_code(t)] if t else []), *([_code("#" + str(ev["id"]).strip())] if _has(ev.get("id")) else [])]
        if kind == "public_text" and _has(msg):
            pub_i += 1
            head = " ".join([f"**{pub_i}.**", *ids, *([jcode(ex)] if ex else [])])
            mk = _key(msg)
            body = f"（内容与{pub_dup[mk]}相同，此处不重复展开。）" if mk and mk in pub_dup else _fence(msg)
            if mk and mk not in pub_dup:
                pub_dup[mk] = f"上方第 {pub_i} 条公开回复"
            ev_parts.append(f"{head}\n\n{body}")
        elif kind != "public_text":
            badge = _EVENT_KINDS.get(kind) or (f"事件 {_code(kind)}" if kind else "事件")
            head = " ".join([*ids, f"**[{badge}]**"])
            is_blk = isinstance(msg, (dict, list)) or (isinstance(msg, str) and ("\n" in msg or "\r" in msg))
            plines.append((f"- {head}\n\n{_fence(msg)}" + (f"\n\n{_fence(ex, 'json')}" if ex else "")) if is_blk else (f"- {head} {opt(msg, '（无附加说明）')}" + (f" {jcode(ex)}" if ex else "")))
    out.append("\n\n".join(ev_parts + (["暂无公开回复。"] if pub_i == 0 else []) + ["### 工具进度与事件", "\n".join(plines) if plines else "暂无工具进度或状态事件。"]))
    if reqs or str(run.get("state") or "").strip() == "waiting_backend":
        out.append("\n\n".join(rb))

    pkt_key, hoff_key = _key(run.get("packet")), _key(run.get("handoff"))
    pkt_txt = "未记录。" if not pkt_key else (f"（与上方《多轮输入与后端回执 · {r_pkt[pkt_key]}》相同，此处不重复展开。）" if pkt_key in r_pkt else _fence(run["packet"], pretty=True))
    ans_txt = "暂无。" if not ans_key else (f"（与上方《多轮输入与后端回执 · {ans_dup}》相同，此处不重复展开。）" if ans_dup else ("（与上方《结构化交接（`handoff`）》内容相同，此处不重复展开。）" if hoff_key and ans_key == hoff_key else _fence(run["answer"])))
    hoff_part = [] if not hoff_key else ["### 结构化交接（`handoff`）", f"（与上方《多轮输入与后端回执 · {r_chk[hoff_key]}》相同，此处不重复展开。）" if hoff_key in r_chk else _fence(run["handoff"], pretty=True)]
    out.append("\n\n".join(["## 本轮输入与最终答复", "### 实际输入（`packet`）", pkt_txt, *hoff_part, "### 原始最终答复（`answer`）", ans_txt]))
    extra = {k: v for k, v in (("run", {k: v for k, v in run.items() if k not in _KNOWN_RUN and _has(v)}), ("room", {k: v for k, v in room_obj.items() if k not in {"id", "room_id"} and _has(v)} if room_obj else {}), ("view", {k: v for k, v in safe.items() if k not in {"run", "events", "room", "backend_requests"} and _has(v)})) if v}
    if extra:
        out.append("## 其他原始字段\n\n" + _fence(extra, "json"))
    return "\n\n".join(out) + "\n"
