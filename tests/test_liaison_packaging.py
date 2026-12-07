"""Exercise the Windows installer with fresh profiles and no provider calls."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest


ROOT = Path(__file__).resolve().parents[1]
PS = shutil.which('pwsh') or shutil.which('powershell')
UV = shutil.which('uv')
CODEX = os.environ.get('CODEX_DESKTOP_EXE') or os.environ.get('CODEX_APP_RUNTIME_CLI_PATH') or shutil.which('codex.exe')
MARKET = 'agent-relay-local'
PLUGIN = 'agent-relay'
PLUGIN_ID = f'{PLUGIN}@{MARKET}'
SKILL = 'gemini-liaison'
VERSION = '0.8.0'


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


async def discover_skills(cwd, env):
    # Only discovery RPCs: no thread, model turn or provider dispatch.
    proc = await asyncio.create_subprocess_exec(
        CODEX, 'app-server', '--listen', 'stdio://', cwd=cwd, env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=2**22)

    async def ask(n, method, params):
        proc.stdin.write((json.dumps({'id': n, 'method': method, 'params': params}) + '\n').encode())
        await proc.stdin.drain()
        async with asyncio.timeout(40):
            while line := await proc.stdout.readline():
                reply = json.loads(line)
                if reply.get('id') == n and 'method' not in reply:
                    if 'error' in reply:
                        raise AssertionError(reply['error'])
                    return reply['result']
        raise EOFError(method)

    try:
        profile = await ask(1, 'initialize', {
            'clientInfo': {'name': 'liaison-packaging-test', 'version': '1'},
            'capabilities': {'experimentalApi': True},
        })
        if Path(profile['codexHome']).resolve() != Path(env['CODEX_HOME']).resolve():
            raise AssertionError(profile['codexHome'])
        proc.stdin.write(b'{"method":"initialized"}\n')
        skills = await ask(2, 'skills/list', {'cwds': [str(cwd)], 'forceReload': True})
        return skills['data'][0]['skills']
    finally:
        try:
            await asyncio.wait_for(proc.communicate(b''), 5)
        except TimeoutError:
            proc.kill()
            await proc.communicate()


class ReleaseMetadata(unittest.TestCase):
    def test_project_and_lock_agree(self):
        project = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']
        lock = tomllib.loads((ROOT / 'uv.lock').read_text(encoding='utf-8'))
        package, = (p for p in lock['package'] if p['name'] == PLUGIN)
        self.assertEqual(project['version'], VERSION)
        self.assertEqual(package['version'], VERSION)
        self.assertEqual({d['name'] for d in package['dependencies']}, {'mcp', 'pywin32'})


@unittest.skipUnless(os.name == 'nt' and PS, 'Windows PowerShell installer')
class LiaisonPackaging(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix='relay packaging ')
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()  # Normalize Windows 8.3 TEMP aliases like the installer.
        self.work = root / 'workspace'
        self.home = root / 'profile'
        self.work.mkdir()
        self.home.mkdir()
        self.env = {k: os.environ[k] for k in ('SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT',
                    'PATH', 'UV_CACHE_DIR', 'UV_OFFLINE', 'UV_LINK_MODE') if k in os.environ}
        if CODEX:
            self.env['CODEX_APP_RUNTIME_CLI_PATH'] = CODEX
            self.env['PATH'] = str(Path(CODEX).parent) + os.pathsep + self.env.get('PATH', '')
        self.env.update(CODEX_HOME=str(self.home), USERPROFILE=str(root), HOME=str(root),
                        APPDATA=str(root / 'roaming'), LOCALAPPDATA=str(root / 'local'),
                        TEMP=str(root), TMP=str(root), UV_PYTHON=sys.executable,
                        RELAY_AGY_BIN=str(root / 'missing-agy.exe'),
                        RELAY_CLAUDE_BIN=str(root / 'missing-claude.exe'))
        self.data = root / 'relay data'
        self.catalog = self.data / 'agent-relay-catalog'
        self.plugin = self.catalog / 'plugins' / PLUGIN
        self.manifest = self.plugin / '.codex-plugin' / 'plugin.json'
        self.runtime = self.data / 'runtime' / 'Scripts' / 'python.exe'

    def command(self, *args):
        p = subprocess.run(args, cwd=self.work, env=self.env, stdin=subprocess.DEVNULL,
                           capture_output=True, encoding='utf-8', errors='replace', timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def install(self, *options, script='Install-Relay.ps1', sync=False):
        python = () if sync else ('-Python', sys.executable)
        return self.command(PS, '-NoProfile', '-NonInteractive', '-File', ROOT / script,
                            '-DataDir', self.data, *python, *options)

    def installed(self):
        rows = json.loads(self.command(CODEX, 'plugin', 'list', '--marketplace', MARKET, '--json'))
        entry, = (p for p in rows['installed'] if p['pluginId'] == PLUGIN_ID)
        return entry['version'], entry['enabled']

    def assert_launcher(self, python):
        manifest = read(self.manifest)
        self.assertEqual(manifest['version'], VERSION)
        self.assertFalse({'website', 'websiteUrl'} & (manifest.keys() | manifest['interface'].keys()))
        launcher = read(self.plugin / manifest['mcpServers'])['mcpServers'][PLUGIN]
        self.assertNotIn('url', launcher)
        self.assertEqual(Path(launcher['command']), Path(python))
        self.assertEqual(launcher['args'], ['-B', '-u', str(ROOT / 'server.py'), '--data-dir', str(self.data)])

    def test_prepare_and_shim_package_the_same_local_skill_without_registering(self):
        self.install('-PrepareOnly')
        def files(folder):
            return {p.relative_to(folder): p.read_bytes() for p in folder.rglob('*') if p.is_file()}
        original = files(self.catalog)
        self.install('-PrepareOnly', script='Install-Panel.ps1')
        self.assertEqual(files(self.catalog), original)
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertFalse((self.home / 'agents').exists())
        market = read(self.catalog / '.agents' / 'plugins' / 'marketplace.json')
        entry, = (p for p in market['plugins'] if p['name'] == PLUGIN)
        self.assertEqual(self.catalog / entry['source']['path'], self.plugin)
        self.assertEqual(files(self.plugin / read(self.manifest)['skills']), files(ROOT / 'skills'))
        self.assert_launcher(sys.executable)

    def assert_plugin_discovered(self):
        skills = asyncio.run(discover_skills(self.work, self.env))
        matches = [s for s in skills if s['name'] == f'{PLUGIN}:{SKILL}' and s['enabled']
                   and Path(s['path']).resolve().is_relative_to(self.home.resolve())]
        item, = matches
        path = Path(item['path'])
        self.assertIn(VERSION, path.parts)
        self.assertEqual(item['interface']['displayName'], 'Gemini 联络员')
        self.assertIn(('mcp', PLUGIN), {(d['type'], d['value']) for d in item['dependencies']['tools']})
        self.assertEqual(path.read_bytes(), (ROOT / 'skills' / SKILL / 'SKILL.md').read_bytes())
        # Launch the cached manifest's actual stdio command directly. The app's
        # nested Windows MCP sandbox isn't needed for this installer check.
        cached = path.parents[2]
        launcher = read(cached / '.mcp.json')['mcpServers'][PLUGIN]
        self.assertEqual(launcher, read(self.plugin / '.mcp.json')['mcpServers'][PLUGIN])
        messages = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
                'protocolVersion': '2025-11-25', 'capabilities': {},
                'clientInfo': {'name': 'liaison-packaging-test', 'version': '1'},
            }},
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
        ]
        env = {**self.env, **launcher['env']}
        async def list_tools():
            proc = await asyncio.create_subprocess_exec(
                launcher['command'], *launcher['args'], cwd=self.work, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL)
            try:
                async with asyncio.timeout(20):
                    for message in messages:
                        proc.stdin.write((json.dumps(message) + '\n').encode())
                        await proc.stdin.drain()
                        if 'id' in message:
                            reply = json.loads(await proc.stdout.readline())
                            self.assertEqual(reply['id'], message['id'])
                            self.assertIn('result', reply, reply)
                    return {t['name'] for t in reply['result']['tools']}
            finally:
                try:
                    await asyncio.wait_for(proc.communicate(b''), 5)
                except TimeoutError:
                    proc.kill()
                    await proc.communicate()
        self.assertTrue({'dispatch', 'read_run', 'bind_liaison'} <= asyncio.run(list_tools()))

    @unittest.skipUnless(CODEX and UV, 'needs Codex CLI and uv')
    def test_clean_install_syncs_a_private_runtime_and_discovers_the_plugin(self):
        self.install(sync=True)
        self.assertTrue(self.runtime.is_file())
        self.assert_launcher(self.runtime)
        self.assertEqual(self.installed(), (VERSION, True))
        self.assertFalse((self.home / 'agents').exists())
        self.assert_plugin_discovered()

    @unittest.skipUnless(CODEX, 'needs Codex CLI with local marketplaces')
    def test_upgrade_040_preserves_existing_ledger_and_refreshes_cached_skill(self):
        from relay.store import Store

        self.install('-PrepareOnly')
        legacy = read(self.manifest)
        legacy['version'] = '0.4.0'
        self.manifest.write_text(json.dumps(legacy), encoding='utf-8')
        (self.plugin / 'skills' / SKILL / 'SKILL.md').write_text(
            '---\nname: gemini-liaison\ndescription: Offline upgrade fixture\n---\nLegacy skill\n', encoding='utf-8')
        store = Store(self.data / 'live')
        room = store.room(str(self.work), 'offline legacy room')['id']
        with store.connection(write=True) as db:
            db.execute("INSERT INTO runs(id, room, agent, task, parents, refs, state, created, answer) "
                       "VALUES(?, ?, 'antigravity', 'legacy job', '[]', '[]', 'done', 0, 'old receipt')",
                       ('run_000000000004', room))
        self.command(CODEX, 'plugin', 'marketplace', 'add', self.catalog)
        self.command(CODEX, 'plugin', 'add', PLUGIN_ID)
        self.assertEqual(self.installed(), ('0.4.0', True))
        before = store.path.read_bytes()
        self.install(script='Install-Panel.ps1')
        self.install()
        self.assertEqual(store.path.read_bytes(), before)
        self.assertEqual(self.installed(), (VERSION, True))
        self.assert_plugin_discovered()
        with store.connection() as db:
            row = db.execute("SELECT room, state, answer FROM runs WHERE id = 'run_000000000004'").fetchone()
            self.assertEqual(tuple(row), (room, 'done', 'old receipt'))

    @unittest.skipUnless(CODEX and UV, 'needs Codex CLI and uv')
    def test_legacy_direct_mcp_registration(self):
        self.command(PS, '-NoProfile', '-NonInteractive', '-File', ROOT / 'Register-Codex.ps1',
                     '-DataDir', self.data, '-Demo')
        registration = tomllib.loads((self.home / 'config.toml').read_text(encoding='utf-8'))
        server = registration['mcp_servers']['agent-relay-demo']
        self.assertEqual(Path(server['command']), self.runtime)
        self.assertEqual(server['args'], ['-B', '-u', str(ROOT / 'server.py'), '--data-dir', str(self.data), '--demo'])
        self.assertNotIn('plugins', registration)
