"""Install the local Relay marketplace, plugin, and isolated runtime on macOS."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parent
MARKET = 'agent-relay-local'
PLUGIN = 'agent-relay'


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=Path.home() / 'Library/Application Support/AgentRelay')
    parser.add_argument('--prepare-only', action='store_true', help='Build the runtime and manifests without modifying Codex settings.')
    args = parser.parse_args()
    data = args.data_dir.expanduser().resolve()
    uv = shutil.which('uv')
    if not uv:
        parser.error('uv is required on PATH')
    codex = os.environ.get('CODEX_APP_RUNTIME_CLI_PATH') or 'codex'
    codex = shutil.which(codex)
    if not args.prepare_only and not codex:
        parser.error('Install the Codex CLI or set CODEX_APP_RUNTIME_CLI_PATH to the executable.')

    runtime = data / 'runtime'
    subprocess.run([uv, 'sync', '--locked', '--project', str(ROOT), '--python', sys.executable],
                   env={**os.environ, 'UV_PROJECT_ENVIRONMENT': str(runtime)}, check=True)
    # Do not resolve the venv interpreter symlink: Python needs its pyvenv.cfg.
    python = runtime / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    subprocess.run([str(python), '-c', 'import mcp, tomllib'], check=True)
    catalog = data / 'agent-relay-catalog'
    plugin = catalog / 'plugins' / PLUGIN
    version = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']['version']
    write_json(catalog / '.agents/plugins/marketplace.json', {
        'name': MARKET, 'interface': {'displayName': 'Agent Relay · Local'},
        'plugins': [{'name': PLUGIN, 'source': {'source': 'local', 'path': './plugins/agent-relay'},
                     'category': 'Productivity', 'policy': {'installation': 'AVAILABLE', 'authentication': 'ON_INSTALL'}}]})
    write_json(plugin / '.codex-plugin/plugin.json', {
        'name': PLUGIN, 'version': version, 'description': 'Local CLI dispatch and work-order transcripts.',
        'skills': './skills/', 'mcpServers': './.mcp.json', 'interface': {'displayName': '子智能体',
        'shortDescription': '直派 CLI 工单，查阅本地实录', 'developerName': 'Agent Relay', 'category': 'Productivity'}})
    # GUI sessions may lack the shell's PATH. Keep the launch environment minimal;
    # never copy the caller's environment or auth/proxy credentials into a manifest.
    env = {'PYTHONUTF8': '1'}
    for tool, var in [('agy', 'RELAY_AGY_BIN'), ('claude', 'RELAY_CLAUDE_BIN')]:
        path = shutil.which(os.environ.get(var) or tool)
        if path:
            env[var] = os.path.abspath(path)
    if codex:
        env['CODEX_APP_RUNTIME_CLI_PATH'] = os.path.abspath(codex)
    write_json(plugin / '.mcp.json', {'mcpServers': {PLUGIN: {'command': str(python),
        'args': ['-B', '-u', str(ROOT / 'server.py'), '--data-dir', str(data)], 'env': env}}})
    shutil.copytree(ROOT / 'skills', plugin / 'skills', dirs_exist_ok=True)
    if args.prepare_only:
        print(f'Prepared local marketplace: {catalog}')
        return
    subprocess.run([codex, 'plugin', 'marketplace', 'add', str(catalog)], check=True)
    subprocess.run([codex, 'plugin', 'add', f'{PLUGIN}@{MARKET}'], check=True)
    print('Installed Agent Relay. Open a Codex chat and call check_agents.')


if __name__ == '__main__':
    main()
