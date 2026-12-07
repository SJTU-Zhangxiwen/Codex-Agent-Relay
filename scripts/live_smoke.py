"""Opt-in: two live turns on the signed-in Antigravity CLI via the MCP wire. No Claude/model mock."""
import argparse
import asyncio
import json
import os
import secrets
import sys
import tempfile
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
TERMINAL = {'done', 'failed', 'blocked', 'cancelled', 'interrupted'}


TOOLS = (
    'open_progress_panel', 'panel_snapshot', 'check_agents', 'open_room', 'list_rooms', 'dispatch', 'bind_liaison', 'post_note',
    'room_status', 'park_run', 'read_run', 'cancel_run', 'backend_requests', 'claim_backend',
    'release_backend_claim', 'attach_backend', 'complete_backend', 'post_feedback', 'forward_feedback', 'record_artifact',
)


async def listed(fetch, field):
    page = await fetch()
    items = list(getattr(page, field))
    while page.nextCursor:
        page = await fetch(cursor=page.nextCursor)
        items.extend(getattr(page, field))
    return items


async def stdio_surface(session, init):
    tools = await listed(session.list_tools, 'tools')
    resources, templates = [], []
    if init.capabilities.resources is not None:
        resources = await listed(session.list_resources, 'resources')
        templates = await listed(session.list_resource_templates, 'resourceTemplates')
    return {
        'tools': sorted(t.name for t in tools),
        'resources': [str(r.uri) for r in resources],
        'resource_templates': [r.uriTemplate for r in templates],
        'ui_tools': sorted(t.name for t in tools if any(
            k == 'ui' or k.startswith(('ui/', 'openai/ui', 'openai/outputTemplate'))
            for k in (t.meta or {}))),
    }


EXPECTED_SURFACE = {'tools': sorted(TOOLS), 'resources': ['ui://agent-relay/progress.html'], 'resource_templates': [], 'ui_tools': ['open_progress_panel', 'panel_snapshot']}


def room_status_matches_read_run(room, run_ids, board, details):
    by_id = {r['id']: r for r in board['runs']}
    fields = ('agent', 'task', 'parents', 'state', 'handoff', 'error_code')
    return (board['room']['id'] == room
            and [r['id'] for r in details] == list(run_ids)
            and len(board['runs']) == len(by_id) == len(run_ids) and set(by_id) == set(run_ids)
            and all(r['room'] == room and all(by_id[r['id']][f] == r[f] for f in fields)
                    for r in details))


def verify_delivery(room, run_ids, board, rows, challenge, expected_note):
    """Evaluate completed MCP reads; this step does not dispatch any work."""
    first, second = rows
    total = challenge['x'] + challenge['y']
    checks = []
    for row, expected in zip(rows, (total, total + 7), strict=True):
        handoff = row['handoff'] or {}
        checks.append(row['state'] == 'done' and row['agent'] == 'antigravity'
                      and handoff.get('format') == 'structured' and str(handoff.get('summary')).strip() == str(expected)
                      and any(challenge['note'] in item for item in handoff.get('evidence', [])))
    first_input, second_input = (r['packet'] or {} for r in rows)
    facts = {
        'room_status_matches_read_run': room_status_matches_read_run(room, run_ids, board, rows),
        'note_injected': all(any((n['id'], n['recipient'], n['body']) == expected_note for n in packet.get('notes', []))
                             for packet in (first_input, second_input)),
        'handoff_injected': (first['parents'] == [] and second['parents'] == [run_ids[0]]
                             and first_input.get('upstream') == [] and second_input.get('upstream') == [
                                 {'id': run_ids[0], 'agent': 'antigravity', 'task': first['task'], 'handoff': first['handoff']}]),
        'ordered': (first['ended'] is not None and second['started'] is not None and first['ended'] <= second['started']),
        'separate_cli_sessions': bool(first['provider_id'] and second['provider_id'] and first['provider_id'] != second['provider_id']),
    }
    return {'checks': checks, **facts, 'passed': all(checks) and all(facts.values())}


async def check(folder):
    project = folder / 'empty-workspace'
    project.mkdir()
    # Forward provider network settings to the real agy process; all Relay reads use stdio.
    transport_env = {k: v for k, v in os.environ.items() if k.upper() in {
        'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY', 'SSL_CERT_FILE', 'RELAY_AGY_BIN'}}
    params = StdioServerParameters(command=sys.executable, args=['-B', '-u', str(ROOT/'server.py'),
        '--data-dir', str(folder/'state'), '--timeout', '95'], env={**transport_env, 'PYTHONUTF8':'1'})
    x, y = (secrets.randbelow(850) + 100 for _ in range(2))
    mark = 'AGY-' + secrets.token_hex(4).upper()
    report = {'transport':'MCP stdio', 'passed':False, 'workspace_contents_before':[item.name for item in project.iterdir()], 'challenge':{'x':x,'y':y,'note':mark}, 'runs':[]}
    def save():
        (folder/'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as session:
        init = await session.initialize()
        if init.serverInfo.name != 'agent-relay': raise RuntimeError('Unexpected MCP server')
        report['stdio_surface'] = await stdio_surface(session, init)
        save()
        if report['stdio_surface'] != EXPECTED_SURFACE:
            raise RuntimeError('Unexpected MCP surface; see result.json for the advertised inventory')
        async def tool(name, **kw):
            r = await session.call_tool(name, kw)
            if r.isError: raise RuntimeError(f'{name}: {r.content}')
            return r.structuredContent if r.structuredContent is not None else json.loads(r.content[0].text)
        health = await tool('check_agents')
        report['mode'] = health['mode']; report['agy_version'] = health['antigravity'].get('version')
        if health['mode'] != 'live' or not health['antigravity']['installed']: raise RuntimeError('Expected an installed, live agy')
        room = (await tool('open_room', workspace=str(project), goal='Antigravity MCP 实机接力验收',
            brief='仅心算；不调用工具，不读写文件。交接单按系统要求的 JSON 输出。'))['id']
        body = f'在 evidence 原样保留测试标记 {mark}。'
        note = await tool('post_note', room_id=room, recipient='antigravity', body=body)
        a = (await tool('dispatch', room_id=room, agent='antigravity', task=f'第一棒：计算 {x}+{y}，summary 只写十进制结果。'))['id']
        b = (await tool('dispatch', room_id=room, agent='antigravity', after=[a], task='第二棒：取上一棒 summary 的数，加 7；summary 只写新结果。'))['id']
        report['room'] = room; report['assignments'] = [a,b]; save()
        print(f'LIVE | agy {report["agy_version"]} | room {room} | first {a} | next {b}', flush=True)
        rows = []
        for key in (a,b):
            deadline = time.monotonic() + 110
            while True:
                row = await tool('read_run', run_id=key, wait_seconds=10, include_packet=True, include_answer=True)
                if row['state'] in TERMINAL or row['state'] == 'waiting_backend': break
                if time.monotonic() >= deadline: raise RuntimeError(f'MCP wait expired for {key}')
            rows.append(row)
            handoff = row.get('handoff') or {}
            report['runs'].append({'run':row['id'],'agent':row['agent'],'parents':row['parents'],'state':row['state'],'error_code':row['error_code'],'error':row['error'],
                'provider_session_present':bool(row['provider_id']), 'seconds':round(row['ended'] - row['started'],2) if row['ended'] is not None and row['started'] is not None else None,
                'summary':handoff.get('summary'), 'format':handoff.get('format'), 'evidence':handoff.get('evidence',[])})
            print(json.dumps(report['runs'][-1],ensure_ascii=True), flush=True); save()
            if row['state'] == 'waiting_backend':  # Arithmetic requires no external worker or receipt.
                report['unexpected_backend_requests'] = [request['id'] for request in row['backend_requests']]
                save()
                return False
        board = await tool('room_status', room_id=room)
        report['room_status'] = {'room': board['room']['id'], 'runs': [
            {f: r[f] for f in ('id', 'agent', 'state', 'parents')} for r in board['runs']]}
        report.update(verify_delivery(room, (a, b), board, rows, report['challenge'], (note['note_id'], 'antigravity', body)))
        save()
        return report['passed']


if __name__ == '__main__':
    ap=argparse.ArgumentParser(description=__doc__); ap.add_argument('--output-parent',type=Path,required=True); args=ap.parse_args()
    args.output_parent.mkdir(parents=True,exist_ok=True)
    folder=Path(tempfile.mkdtemp(prefix='live-agy-',dir=args.output_parent)).resolve(); print('Evidence:', folder/'result.json',flush=True)
    sys.exit(0 if asyncio.run(check(folder)) else 1)
