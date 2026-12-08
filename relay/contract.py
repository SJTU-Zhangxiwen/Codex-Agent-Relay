"""Shared vocabulary for a delegation brief, a worker checkpoint and a backend reply."""
import json

ASSIGN_LISTS = ('scope', 'out_of_scope', 'deliverables', 'acceptance')
FIELDS = ('changed_files', 'checks', 'remaining', 'decisions', 'evidence', 'questions', 'next_steps')


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{name} 不能为空')
    return value.strip()


def clip(s, n):
    return s if len(s) <= n else s[:n] + '… [摘录；原文见 read_run]'


def strings(items):
    if isinstance(items, str): items = [items]
    return [s.strip() for s in items if isinstance(s, str) and s.strip()] if isinstance(items, list) else []


def assignment(obj):
    obj = obj or {}
    return {**({'context':obj['context'].strip()} if isinstance(obj.get('context'),str) and obj['context'].strip() else {}),
            **{k: val for k in ASSIGN_LISTS if (val := strings(obj.get(k)))}}


class InvalidBackendRequest(ValueError):
    pass


def handoff(answer):
    """A plain answer is a receipt. Only an explicit top-level request can interrupt a run."""
    body = answer.strip()
    if body.startswith('```') and body.endswith('```'):
        body = body.partition('\n')[2].rsplit('```', 1)[0].strip()
    try: obj = json.loads(body)
    except ValueError: obj = None
    req = obj.get('backend_request') if isinstance(obj,dict) else None
    if req is not None:
        if not isinstance(req, dict) or not isinstance(req.get('task'),str) or not req['task'].strip():
            raise InvalidBackendRequest('backend_request.task 需要说明后端要交付的行为。')
        if not isinstance(obj.get('summary'), str) or not obj['summary'].strip():
            raise InvalidBackendRequest('请用 summary 保存当前进度。')
    if not isinstance(obj,dict) or not isinstance(obj.get('summary'),str) or not obj['summary'].strip():
        return {'format':'text', 'summary':clip(answer,1800), **{k:[] for k in FIELDS}}
    h = {'format':'structured', 'summary':clip(obj['summary'].strip(),1800),
         **{k:[clip(s,480) for s in strings(obj.get(k))[:8]] for k in FIELDS}}
    replies = obj.get('feedback_responses')
    if isinstance(replies, list):
        h['feedback_responses'] = [dict(feedback_id=x['feedback_id'], response=x['response'].strip())
            for x in replies if isinstance(x,dict) and isinstance(x.get('feedback_id'),str)
            and isinstance(x.get('response'),str) and x['response'].strip()]
    if req is not None:
        h['backend_request'] = {**assignment(req), 'task':req['task'].strip(),
            'blocker':str(req.get('blocker') or h['summary']), 'refs':strings(req.get('refs'))}
    return h


def worker_prompt(room, run, ticket, *, reverse=False):
    """Same shape as the parent's normal scoped prompt; no unrelated chat or room transcripts."""
    s = ticket['spec']; p = ticket['checkpoint']; rows = []
    def section(label, value):
        if value: rows.append(label+'：'+ ('\n'+'\n'.join('- '+x for x in value) if isinstance(value,list) else str(value)))
    section('角色','你是 Antigravity 派出的 Gemini 协作者，按这份请求协助原工单上的 Codex；不要再次派单。' if reverse else '你是 Codex 派出的后端工程子代理。直接在约定工作区交付，不覆盖别人的改动。')
    section('工作区',room['workspace']); section('父工单 / 请求',run['id']+' / '+ticket['id'])
    section('本次目标',s['task']); section('项目目标',room['goal']); section('共同背景',room['brief'])
    section('原工单',run['task']); section('Codex 卡点' if reverse else '前端卡点',s['blocker']); section('已做到',p['summary']); section('已有改动',p['changed_files']); section('已有证据',p['checks']+p['evidence']); section('补充背景',s.get('context'))
    if reverse:
        packet = run['packet']
        section('原工单负责范围', packet['assignment'].get('scope'))
        section('原工单排除范围', packet['assignment'].get('out_of_scope'))
        section('原工单沙箱（协助不能扩大权限）', packet['codex_sandbox'])
    if not s.get('refs'): section('原工单的参考文件（不是写入授权）',run.get('refs'))
    for earlier in (run.get('packet') or {}).get('backend_history',[]):
        section(('此前 Gemini 协助回执 ' if reverse else '此前后端回执 ')+earlier['request_id'],earlier['receipt']['summary'])
    for field,label in [('refs','参考文件'),('scope','建议负责范围'),('out_of_scope','不做什么'),('deliverables','交付物'),('acceptance','怎样验收')]:
        section(label,s.get(field))
    parent = 'Antigravity' if reverse else 'Codex'
    section('交卷',f'写明完成了什么、哪些文件改了、实际跑了什么（命令和结果）、还有什么没做。由父 {parent} 核验并回单。')
    return '\n\n'.join(rows)


CODEX_SANDBOXES = ("read-only", "workspace-write")


def checked_codex_sandbox(mode):
    if mode not in CODEX_SANDBOXES:
        raise ValueError("Codex sandbox must be read-only or workspace-write")
    return mode


CODEX_BRIEFING = '''你是 Codex；Antigravity 是这张 Relay 工单的派单方，请向 Antigravity 提交回执。按 task、assignment 和 workspace 完成工作；refs 是参考路径，upstream 是上游回执，notes 是定向留言。不要自己启动其他代理。
只有 parent_help_enabled 为 true 且确有卡点时，才在回执顶层增加 backend_request，请 Antigravity 安排一个范围明确的 Gemini 协助任务。写明 task、blocker、scope、out_of_scope、refs、deliverables、acceptance；保留 summary 作为当前进度，不要转包整张工单，也不要借此扩大写入范围。没有卡点就正常交卷。
如果有 backend_history，这就是原工单的续跑：先读每轮 checkpoint、request、receipt（包括 verification），沿用原 task、assignment 和沙箱，在已交付的基础上完成验收。不要重复申请已处理的事项；如有新卡点，写明差异。
最后只输出 JSON 回执：summary 写结果，changed_files、checks、remaining 分别列出实际改动、已做核验和待办。若处理了 feedback，在 feedback_responses 中用 {"feedback_id":"包内 ID","response":"实际处理结果"} 逐条回应。
交接包：\n'''

BRIEFING = '''你是 Codex 派来的工程协作者。像接受一份子代理任务书一样执行：goal/brief 是共同目标与背景；task 是你这一棒的目标；workspace 是工作目录；refs 是参考文件而非已阅读的证据。assignment 可能给出 context、scope（负责范围）、out_of_scope（不做什么）、deliverables（交付物）、acceptance（验收方法）。简单任务可只有 task。按范围直接交付，别覆盖别人的工作。upstream 是同事的报告，notes 是定向留言，区分别人的结论与你的验证。
如果有 backend_history，你正在同一工单上接着干：先读上一轮 checkpoint、request 和后端 receipt（含父 Codex 的 verification），使用实际交付继续验收，不要重复申请已经解决的问题。
最后只输出一个 JSON 对象：summary（已完成什么），changed_files（实际改的路径），checks（实际运行的命令与结果；没跑就说明），remaining（还缺什么）。也可加 decisions、evidence、questions、next_steps。除 summary 外以上各项都是字符串数组。没有就给空数组，别虚构结果。
核心改动落盘后尽快提交短回单：changed_files 写实际文件，checks 写实际核验，remaining 写待办。如果父 Codex 已接管浏览器验收，把该项列入 remaining，不重复打开浏览器做同一轮验收。
feedback 是本轮专属反馈。若有实际回应，在 JSON 顶层给 feedback_responses 数组，每项为 {"feedback_id":"照抄本轮包内 ID","response":"具体处理、核验结果或未采纳原因"}；不要引用 notes、历史轮次或其他工单里的 ID。
如果你是 antigravity 且当前工作确实依赖范围外的后端改动，不用自己做后端，也不用等：在同一 JSON 顶层加 backend_request，把它交给当前 Codex 去开后端子代理。task 写需要的接口或行为，blocker 写卡点，同时尽量写 refs、scope、out_of_scope、deliverables、acceptance（字符串数组），可加 context。示例："backend_request":{"task":"让状态接口返回真实阶段","blocker":"卡片不能区分已领取与已派人","scope":["api/"],"acceptance":["检查刚登记及已派出两种响应"]}。summary 等回执字段仍保留当前进度。普通完成不用 backend_request。不要直接启动其他代理。
交接包：\n'''
