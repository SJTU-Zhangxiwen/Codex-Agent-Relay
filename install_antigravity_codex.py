"""Register the Antigravity -> Codex desk and its natural-language routing skill."""
import argparse
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--workspace', type=Path, help='Optional read-only fallback; normally use the active project')
    p.add_argument('--codex', help='Path to native Codex CLI executable')
    p.add_argument('--sandbox', choices=('read-only','workspace-write'), default='read-only', help='Maximum permission. Individual jobs still default to read-only.')
    args = p.parse_args()
    if not importlib.util.find_spec('mcp') or (os.name == 'nt' and not importlib.util.find_spec('win32job')):
        p.error('Run with the Relay runtime Python (or uv sync --locked first).')
    workspace = args.workspace.expanduser().resolve(strict=True) if args.workspace else None
    if workspace and not workspace.is_dir():
        p.error('Workspace is not a directory')
    agy = shutil.which('agy.exe' if os.name == 'nt' else 'agy')
    codex = shutil.which(args.codex or os.environ.get('CODEX_APP_RUNTIME_CLI_PATH') or ('codex.exe' if os.name == 'nt' else 'codex'))
    if not agy or not codex or (os.name == 'nt' and Path(codex).suffix.lower() != '.exe'):
        p.error('Need agy and a native Codex executable; use --codex if it is not on PATH.')
    root = Path(__file__).resolve().parent
    src = root/'antigravity/skills/relay-codex/SKILL.md'
    target = Path.home()/'.gemini/config/skills/relay-codex/SKILL.md'
    data = src.read_bytes()
    subprocess.run([agy,'mcp','add','--type','stdio','codex-cli','--',sys.executable,'-B','-u',
                    str(root/'reverse_codex.py'),'--codex',codex,'--sandbox',args.sandbox,
                    *(['--workspace',str(workspace)] if workspace else [])],check=True)
    target.parent.mkdir(parents=True,exist_ok=True)
    if target.exists() and target.read_bytes()!=data:
        shutil.copy2(target,target.with_name('SKILL.md.bak'))
    target.write_bytes(data)
    print('Installed relay-codex skill and codex-cli MCP. Refresh the connection in Antigravity.')


if __name__ == '__main__':
    main()
