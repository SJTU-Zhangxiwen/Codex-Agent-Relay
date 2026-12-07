"""Run with python3.11+ scripts/verify_macos_install.py on a Mac with uv and codex."""
import asyncio
from datetime import timedelta
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = 'agent-relay'
MARKET = 'agent-relay-local'
PLUGIN_ID = f'{PLUGIN}@{MARKET}'
REQUIRED_TOOLS = {'check_agents', 'open_room', 'list_rooms', 'room_status', 'dispatch', 'read_run'}


def run(args, *, cwd, env, timeout=90, check=True):
    cmd = list(map(str, args))
    try:
        result = subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, encoding='utf-8', errors='replace', timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f'{shlex.join(cmd)} timed out after {timeout}s; stderr: {exc.stderr!r}') from exc
    if check and result.returncode:
        raise RuntimeError(f'{shlex.join(cmd)} exited {result.returncode}\n{result.stdout}\n{result.stderr}')
    return result


def enabled_in_json(payload, version):
    # CLI releases use either a flat array or a named collection. Never count an
    # entry merely because the plugin is *available* from the marketplace.
    rows = payload
    if isinstance(payload, dict):
        rows = payload.get('installed', payload.get('plugins'))
    if not isinstance(rows, list):
        return None  # unknown layout: use the CLI's status column instead
    for row in rows:
        if not isinstance(row, dict):
            continue
        identity = row.get('pluginId') or row.get('id')
        if not (identity == PLUGIN_ID or (not identity and row.get('name') == PLUGIN
                                          and row.get('marketplaceName') == MARKET)):
            continue
        if 'enabled' not in row:
            return None
        return (row['enabled'] is True and row.get('installed', True) is True
                and row.get('version', version) == version)
    return False if not rows else None


def verify_registration(codex, version, work, env):
    args = [codex, 'plugin', 'list', '--marketplace', MARKET]
    result = run([*args, '--json'], cwd=work, env=env, check=False)
    if not result.returncode:
        try:
            enabled = enabled_in_json(json.loads(result.stdout), version)
        except json.JSONDecodeError:
            enabled = None
        if enabled is True:
            return
        if enabled is False:
            raise RuntimeError(f'Expected enabled {PLUGIN_ID} {version}; plugin list returned:\n{result.stdout}')
    text = run(args, cwd=work, env=env, check=False)
    pattern = rf'^\s*{re.escape(PLUGIN_ID)}\s+installed,\s*enabled\s+{re.escape(version)}(?:\s|$)'
    if text.returncode or not re.search(pattern, text.stdout, re.MULTILINE):
        raise RuntimeError(f'Cannot confirm enabled {PLUGIN_ID} {version}.\n'
                           f'plugin list --json ({result.returncode}): {result.stdout}\n{result.stderr}\n'
                           f'plugin list ({text.returncode}): {text.stdout}\n{text.stderr}')


async def probe(manifest, data, work, room_id):
    # Only the installed interpreter enters here; the outer Python needs no pip packages.
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    if Path(sys.prefix).resolve() != data / 'runtime':
        raise RuntimeError(f'Expected installed runtime, got sys.prefix={sys.prefix}')
    cfg = json.loads(manifest.read_text(encoding='utf-8'))['mcpServers'][PLUGIN]
    args = cfg['args']
    # Don't resolve the executable symlink: that would also accept the base Python.
    if Path(cfg['command']) != Path(sys.executable):
        raise RuntimeError(f"Cached command {cfg['command']!r} is not installed Python {sys.executable}")
    if '--data-dir' not in args or args[args.index('--data-dir') + 1:][:1] != [str(data)] or '--demo' in args:
        raise RuntimeError(f'Expected a live launcher using --data-dir {data}; got args={args!r}')
    params = StdioServerParameters(**{**cfg, 'env': {**os.environ, **cfg.get('env', {})}})
    async with stdio_client(params) as (rx, tx), ClientSession(rx, tx, read_timeout_seconds=timedelta(seconds=35)) as session:
        init = await session.initialize()
        if init.serverInfo.name != PLUGIN:
            raise RuntimeError(f'Unexpected MCP server: {init.serverInfo}')
        names = set()
        page = await session.list_tools()
        while True:
            names.update(t.name for t in page.tools)
            if not page.nextCursor:
                break
            page = await session.list_tools(cursor=page.nextCursor)
        if missing := REQUIRED_TOOLS - names:
            raise RuntimeError(f'tools/list missing {sorted(missing)}; received {sorted(names)}')

        async def call(name, **arguments):
            result = await session.call_tool(name, arguments)
            if result.isError:
                raise RuntimeError(f'{name} failed: {result.content}')
            return result.structuredContent if result.structuredContent is not None else json.loads(result.content[0].text)

        # Local readiness only: no dispatch, no login and no model turns.
        health = await call('check_agents')
        if health.get('mode') != 'live':
            raise RuntimeError(f"check_agents returned mode={health.get('mode')!r}; expected live")
        goal = 'macOS installation acceptance'
        if not room_id:
            room_id = (await call('open_room', workspace=str(work), goal=goal))['id']
            if not isinstance(room_id, str) or not room_id:
                raise RuntimeError(f'open_room returned invalid id: {room_id!r}')
        rooms = (await call('list_rooms'))['rooms']
        board = await call('room_status', room_id=room_id)
        if not any(r['id'] == room_id for r in rooms) or (board['room']['id'], board['room']['goal'],
                board['room']['workspace'], board['runs']) != (room_id, goal, str(work), []):
            raise RuntimeError(f'Expected saved room {room_id} with no runs; list={rooms!r}, board={board!r}')
        return room_id


def verify():
    if sys.platform != 'darwin':
        raise RuntimeError('This acceptance test requires macOS (Darwin).')
    uv = shutil.which('uv')
    codex = shutil.which(os.environ.get('CODEX_APP_RUNTIME_CLI_PATH') or 'codex')
    if not (uv and codex):
        raise RuntimeError('Need uv and codex on PATH (or set CODEX_APP_RUNTIME_CLI_PATH).')
    version = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']['version']
    with tempfile.TemporaryDirectory(prefix='relay macOS ') as tmp:
        base = Path(tmp).resolve()
        home, data, work = base / 'codex home', base / 'relay data', base / 'workspace'
        home.mkdir()
        work.mkdir()
        env = {**os.environ, 'CODEX_HOME': str(home), 'CODEX_APP_RUNTIME_CLI_PATH': codex,
               'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONNOUSERSITE': '1', 'NO_COLOR': '1'}
        for key in ('PYTHONPATH', 'PYTHONHOME', 'VIRTUAL_ENV', 'UV_PROJECT_ENVIRONMENT'):
            env.pop(key, None)
        python = data / 'runtime/bin/python'
        manifest = home / 'plugins/cache' / MARKET / PLUGIN / version / '.mcp.json'
        room_id = ''
        for phase in ('fresh install', 'reinstall'):
            print(f'[{phase}] running installer (isolated CODEX_HOME={home})', flush=True)
            run([uv, 'run', '--no-project', '--python', '3.11', 'python', 'install_relay.py',
                 '--data-dir', data], cwd=ROOT, env=env, timeout=300)
            print(f'[{phase}] checking CLI registration for {PLUGIN_ID} {version}', flush=True)
            verify_registration(codex, version, work, env)
            print(f'[{phase}] probing cached stdio: {manifest}', flush=True)
            for path in (manifest, python):
                if not path.is_file():
                    raise RuntimeError(f'Missing installed file: {path}')
            result = run([python, '-I', '-B', Path(__file__).resolve(), '--probe', manifest, data, work, room_id],
                         cwd=work, env=env)
            room_id = json.loads(result.stdout)
            print(f'[{phase}] checked tools and read room {room_id}', flush=True)
    print('PASS: enabled plugin, cached live stdio, and room preserved across reinstall (no model turns).')


if __name__ == '__main__':
    if sys.argv[1:2] == ['--probe']:
        # Preserve the full MCP exception group / server stderr for the parent diagnostic.
        print(json.dumps(asyncio.run(probe(*map(Path, sys.argv[2:5]), sys.argv[5]))))
    else:
        try:
            verify()
        except (OSError, RuntimeError, ValueError) as exc:
            sys.exit(f'FAIL: {exc}')
