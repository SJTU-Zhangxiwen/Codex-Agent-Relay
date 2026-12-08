"""Local deterministic fixture: no model, network, project file reads or writes."""
import json
import sys
import time


def emit(value):
    print(json.dumps(value, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    agent = sys.argv[1]
    raw = sys.stdin.buffer.read().decode("utf-8")
    if agent == "antigravity":
        raw = json.loads(raw)["message"]["content"]
    packet = json.loads(raw.split("交接包：\n", 1)[1])
    upstream = packet["upstream"]
    if agent == "codex":
        emit({"type": "thread.started", "thread_id": "demo-codex"})
        emit({"type": "turn.started"})
    else:
        emit({"type": "system", "subtype": "init"} if agent == "claude" else {"event": "init"})
    time.sleep(.7)
    if agent == 'antigravity' and packet['task'].startswith('[demo:backend]'):
        history=packet.get('backend_history',[])
        if not history:
            answer={'summary':'卡片骨架就绪，缺少状态字段。','changed_files':[], 'checks':['离线模拟，未改文件'],
                    'remaining':['接入真实阶段'], 'backend_request':{'task':'返回状态阶段', 'blocker':'无法判断是否已派人',
                    'scope':['api/'], 'acceptance':['接口返回已登记和已派出两种阶段']}}
        else:
            answer={'summary':'收到后端回执：'+history[-1]['receipt']['summary'], 'evidence':[history[-1]['request_id']],
                    'changed_files':[], 'checks':['离线模拟，未改文件'], 'remaining':[]}
    elif upstream:
        proof = [p["id"] + " · " + p["handoff"]["summary"] for p in upstream]
        answer = {"summary": "已收到上游交接，建议补充同一时间入队的测试样例。", "decisions": ["按入队序号打破平局。"], "evidence": proof, "questions": [], "next_steps": ["由 Codex 决定是否在真实项目中验证。"]}
    else:
        answer = {"summary": "建议把任务排序与页面展示分开；先约定排序，再讨论界面。", "decisions": ["先按优先级，再按入队时间。"], "evidence": ["离线演示：未读取项目文件，未运行项目测试。"], "questions": ["两个任务同时入队时，谁在前面？"], "next_steps": ["请下一棒检查并列顺序。"]}
    if packet["notes"]:
        answer.setdefault("evidence", []).extend("留言 #" + str(n["id"]) + " · " + n["body"] for n in packet["notes"])
    time.sleep(.35)
    reply = json.dumps(answer, ensure_ascii=False)
    if agent == "codex":
        emit({"type": "item.completed", "item": {"id": "answer", "type": "agent_message", "text": reply}})
        emit({"type": "turn.completed"})
    else:
        emit({"type":"result", "subtype":"success", "is_error":False, "session_id":"demo-claude", "result":reply} if agent == "claude" else {"event":"result", "result":{"status":"SUCCESS", "conversation_id":"demo-agy", "response":reply}})
