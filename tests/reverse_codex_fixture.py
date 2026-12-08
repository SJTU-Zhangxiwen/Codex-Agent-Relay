"""Offline subprocesses for the reverse MCP integration tests; not a mock ledger."""
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time


def host(root, ledger_name, sandbox=None):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from reverse_codex import make_mcp

    options = {} if sandbox is None else {'sandbox': sandbox}
    make_mcp(workspace=root / 'workspace with spaces', codex=os.environ['RELAY_CODEX_BIN'],
             command_prefix=('-B', '-u', str(Path(__file__).resolve())),
             data_dir=root / ledger_name, **options).run(transport='stdio')


def emit(kind, **fields):
    print(json.dumps({'type': kind, **fields}), flush=True)


def packet_from(prompt):
    # Ignore the human-readable briefing (including any example JSON in it).
    decoder = json.JSONDecoder()
    for match in re.finditer(r'\{', prompt):
        try:
            value, _ = decoder.raw_decode(prompt, match.start())
        except ValueError:
            continue
        if isinstance(value, dict) and {'run_id', 'task', 'workspace'} <= value.keys():
            return value
    raise ValueError('missing work packet on Codex stdin')


def cli():
    argv = sys.argv[1:]
    assert 'exec' in argv and '--json' in argv and argv[-1] == '-', argv
    prompt = sys.stdin.buffer.read().decode('utf-8')
    packet = packet_from(prompt)
    tag = packet['task'].split()[0]
    assert re.fullmatch('[a-z-]+', tag), tag
    root = Path(os.environ['REVERSE_FIXTURE_DIR'])
    # Exclusive create makes an unintended replay visible, even after an MCP restart.
    invocation = f"{tag}-{packet['turn']}" if tag == 'ask-parent' else tag
    with (root / f'call-{invocation}.json').open('x', encoding='utf-8') as f:
        json.dump(dict(argv=argv, cwd=str(Path.cwd()), packet=packet), f)
    emit('thread.started', thread_id='thread-' + tag)
    emit('turn.started')
    if tag == 'fail':
        emit('turn.failed', error={'message': 'offline fixture failure'})
        sys.exit(17)
    if tag.startswith('hold-'):
        # The database is a portable OS lock oracle for the cancellation test.
        with sqlite3.connect(root / f'{tag}.lock') as lock:
            lock.execute('BEGIN EXCLUSIVE')
            emit('item.completed', item={'id': 'progress', 'type': 'agent_message',
                                         'phase': 'commentary', 'text': 'inspect checkpoint ' + tag})
            (root / (tag + '.entered')).touch()
            deadline = time.monotonic() + 45
            while not (root / (tag + '.release')).exists():
                if time.monotonic() > deadline:
                    sys.exit('test never released this worker')
                time.sleep(.025)
    changed = []
    if tag == 'edit' and 'workspace-write' in argv:
        Path('from-fixture.txt').write_text('workspace opt-in', encoding='utf-8')
        changed.append('from-fixture.txt')
    receipt = {'summary': 'receipt/' + tag, 'checks': ['check/' + tag], 'changed_files': changed,
               'feedback_responses': [{'feedback_id': f['feedback_id'], 'response': 'verified/' + tag}
                                      for f in packet.get('feedback', [])]}
    if tag == 'ask-parent':
        if packet['turn'] == 1:
            receipt.update(summary='draft ready; waiting for a label', backend_request={
                'task': 'Ask Gemini to choose the label', 'blocker': 'label not yet chosen'})
        elif packet['turn'] == 2:
            prior, = packet['backend_history']
            receipt['summary'] = 'final label: ' + prior['receipt']['summary']
        else:
            sys.exit('unexpected extra Codex turn')
    emit('item.completed', item={'id': 'answer', 'type': 'agent_message', 'text': json.dumps(receipt)})
    emit('turn.completed', usage={'input_tokens': 5, 'cached_input_tokens': 0, 'output_tokens': 3})


if __name__ == '__main__':
    if sys.argv[1:2] == ['--host']:
        host(Path(sys.argv[2]), *sys.argv[3:])
    else:
        cli()
