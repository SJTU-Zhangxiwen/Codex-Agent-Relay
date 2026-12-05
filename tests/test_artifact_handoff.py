"""Run with unittest discover; provider fixture only replaces CLI executable discovery."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
PAYLOAD = b'{"version": 1, "value": "relay"}\n'
FILENAME = '交接.json'


def provider():
    raw = json.loads(sys.stdin.buffer.read())["message"]["content"]
    packet = json.loads(raw.split('交接包：\n', 1)[1])
    if packet['task'] == 'write then hang':
        Path(FILENAME).write_bytes(PAYLOAD)
        print(json.dumps({'event': 'init'}), flush=True)
        time.sleep(60)  # No final result: the real relay timeout must stop this process.
    else:
        path, = packet['refs']
        data = Path(path).read_bytes()
        assert json.loads(data)['version'] == 1
        reply = {'summary': '已独立读回文件', 'evidence': [hashlib.sha256(data).hexdigest()]}
        print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': json.dumps(reply)}}))


def fixture_server():
    from relay import cli
    import server
    cli.executable = lambda agent: [sys.executable, '-B', '-u', __file__, 'provider']
    sys.argv.pop(1)
    server.main()


if __name__ == '__main__' and sys.argv[1:2] == ['provider']:
    provider()
    sys.exit()
if __name__ == '__main__' and sys.argv[1:2] == ['fixture-server']:
    fixture_server()
    sys.exit()

from relay.artifacts import SCHEMA, artifacts_for, list_artifacts, record_artifact
from relay.store import Store


def ledger(directory):
    store = Store(directory)
    with store.connection() as db:
        db.executescript(SCHEMA)  # Same migration hook as tracking.SCHEMA, idempotent.
    return store


class ArtifactReceipt(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = ledger(self.root / 'db')
        self.room = self.store.room(str(self.root), '验收')['id']
        self.run = self.store.dispatch(self.room, 'antigravity', '整理')['id']
        self.file = self.root / FILENAME
        self.file.write_bytes(PAYLOAD)

    def test_other_workspace_file_is_not_this_runs_artifact(self):
        with tempfile.TemporaryDirectory() as sibling:
            other = Path(sibling) / FILENAME
            other.write_bytes(PAYLOAD)
            with self.assertRaisesRegex(ValueError, '工作目录'):
                record_artifact(self.store, self.run, str(other), ['checked'])
        self.assertEqual(artifacts_for(self.store, self.run), [])

    def test_byte_version_evidence_and_restart(self):
        record = lambda **kw: record_artifact(self.store, self.run, FILENAME, ['parsed JSON; version=1'], **kw)
        self.assertEqual(self.store.claim('antigravity')['id'], self.run)
        expected = hashlib.sha256(PAYLOAD).hexdigest()
        first = record(expected_sha256=expected)
        self.assertEqual((first['sha256'], first['size_bytes'], first['path'], first['remaining']),
                         (expected, len(PAYLOAD), str(self.file), []))
        self.assertEqual(record(), first)  # An identical server retry is not another receipt.
        self.file.write_bytes(PAYLOAD.replace(b'relay', b'RELAY'))  # same name and length
        with self.assertRaisesRegex(ValueError, '(?i)sha256'):
            record(expected_sha256=expected)
        self.assertEqual(artifacts_for(self.store, self.run), [first])
        second = record(remaining=['视觉未验'])
        self.assertNotEqual(second['sha256'], expected)
        self.file.unlink()  # Reading historical evidence must not re-hash today's file.
        reopened = Store(self.store.folder)
        self.assertEqual(artifacts_for(reopened, self.run), [first, second])
        with reopened.connection() as db:
            self.assertEqual(list_artifacts(db, self.run), [first, second])
        other = reopened.dispatch(self.room, 'antigravity', '另一单')['id']
        self.assertEqual(artifacts_for(reopened, other), [])
        self.assertEqual(reopened.state(self.run), 'running')

    def test_no_receipt_without_file_and_explicit_evidence(self):
        for path, checks in [(FILENAME, []), (FILENAME, [' ']), ('.', ['read']), ('missing', ['read'])]:
            with self.subTest(path=path, checks=checks), self.assertRaises((ValueError, OSError)):
                record_artifact(self.store, self.run, path, checks)
        self.assertEqual(artifacts_for(self.store, self.run), [])


class TimeoutHandoff(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_then_independent_read_vs_after(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        with tempfile.TemporaryDirectory() as wd:
            root = Path(wd).resolve()
            params = StdioServerParameters(command=sys.executable, args=[
                '-B', '-u', str(Path(__file__).resolve()), 'fixture-server', '--timeout', '2',
                '--data-dir', str(root / 'state')], env={'PYTHONUTF8': '1'})
            async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as session:
                await session.initialize()

                async def call(name, **args):
                    result = await session.call_tool(name, args)
                    self.assertFalse(result.isError, result.content)
                    return result.structuredContent or json.loads(result.content[0].text)

                async def detail(key):
                    return await call('read_run', run_id=key, wait_seconds=15, include_packet=True)

                room = (await call('open_room', workspace=str(root), goal='超时不抹掉已写文件'))['id']

                async def dispatch(task, **kw):
                    return (await call('dispatch', room_id=room, agent='antigravity', task=task, **kw))['id']

                source = await dispatch('write then hang')
                failed = await detail(source)
                self.assertEqual((failed['state'], failed['error_code'], failed['handoff']), ('failed', 'timeout', None))
                data = (root / FILENAME).read_bytes()
                self.assertEqual(json.loads(data), {'version': 1, 'value': 'relay'})
                digest = hashlib.sha256(data).hexdigest()
                evidence = ['父进程独立 read_bytes + json.loads：version=1, value=relay']
                receipt = await call('record_artifact', run_id=source, path=FILENAME, checks=evidence,
                                     remaining=['未验线上模型'], expected_sha256=digest)
                blocked = await dispatch('read reference', after=[source], refs=[FILENAME])
                fresh = await dispatch('read reference', refs=[FILENAME])
                denied, accepted = await detail(blocked), await detail(fresh)
                self.assertEqual((denied['state'], denied['error_code'], denied['started'], denied['packet']),
                                 ('blocked', 'dependency', None, None))
                self.assertEqual((accepted['state'], accepted['parents'], accepted['packet']['upstream']), ('done', [], []))
                self.assertEqual(accepted['handoff']['evidence'], [receipt['sha256']])
                failed = await detail(source)
                self.assertEqual((failed['state'], failed['artifacts']), ('failed', [receipt]))
                compact = await call('read_run', run_id=source, compact=True)
                self.assertEqual(compact['artifact_count'], 1)
                transcript = Path(failed['transcript_path']).read_text(encoding='utf-8')
                for token in [source, 'timeout', digest, evidence[0], receipt['remaining'][0]]:
                    self.assertIn(token, transcript)
                if out := os.getenv('RELAY_HANDOFF_PROOF'):
                    rows = [failed, denied, accepted]
                    proof = {'room': room, 'provider': 'offline CLI subprocess fixture', 'timeout_seconds': 2,
                             'receipt': receipt, 'runs': [{k: row[k] for k in ('id', 'task', 'parents', 'refs', 'state',
                                 'started', 'ended', 'error_code', 'error', 'handoff')} for row in rows]}
                    (Path(out).parent / 'source-transcript.md').write_text(transcript, encoding='utf-8')
                    (Path(out).parent / FILENAME).write_bytes(data)
                    Path(out).write_text(json.dumps(proof, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
