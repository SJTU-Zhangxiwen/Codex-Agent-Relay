"""Parent-supplied verification of a single file version, independent of run success."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time

from .contract import dump, text

SCHEMA = '''
CREATE TABLE IF NOT EXISTS run_artifacts(
    id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id), path TEXT NOT NULL, sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL, checks TEXT NOT NULL, remaining TEXT NOT NULL, created REAL NOT NULL,
    UNIQUE(run_id, path, sha256, checks, remaining)
);
CREATE INDEX IF NOT EXISTS artifact_history ON run_artifacts(run_id, id);
'''


def _receipt(row):
    return {**dict(row), 'checks': json.loads(row['checks']), 'remaining': json.loads(row['remaining'])}


def list_artifacts(db, key):
    """Oldest first; use the caller's snapshot, without opening a connection or reading files."""
    return [_receipt(row) for row in db.execute('SELECT * FROM run_artifacts WHERE run_id=? ORDER BY id', (key,))]


def artifacts_for(store, run_id):
    with store.connection() as db:
        store._one(db, 'runs', run_id)
        return list_artifacts(db, run_id)


def _items(values, name):
    if not isinstance(values, (list, tuple)):
        raise ValueError(f'{name} 必须是字符串列表')
    return [text(value, name) for value in values]


def record_artifact(store, run_id, path, checks, remaining=(), expected_sha256=None):
    """Record explicit checks; pass the digest of the bytes checked if the file may change."""
    checks = _items(checks, 'checks')
    if not checks:
        raise ValueError('checks 需要至少一条实际核验证据')
    remaining = _items(remaining, 'remaining')
    with store.connection() as db:
        run = store._one(db, 'runs', run_id)
        workspace = Path(store._one(db, 'rooms', run['room'])['workspace'])
    file = (workspace / path).resolve(strict=True)
    if not file.is_relative_to(workspace.resolve()):
        raise ValueError('产物不在本单的工作目录中')
    if not file.is_file():
        raise ValueError('path 必须指向单个常规文件')
    digest = hashlib.sha256()
    size = 0
    with file.open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    sha = digest.hexdigest()
    if expected_sha256 is not None and text(expected_sha256, 'expected_sha256').lower() != sha:
        raise ValueError(f'expected_sha256 不匹配：当前读到 {sha}；未登记，请重新核验该版本。')

    identity = (run_id, str(file), sha, dump(checks), dump(remaining))
    # Keep the hash outside the writer lock. The receipt identifies bytes, not a promise about future reads.
    with store.connection(True) as db:
        row = db.execute('SELECT * FROM run_artifacts WHERE run_id=? AND path=? AND sha256=? AND checks=? AND remaining=?',
                         identity).fetchone()
        if row is None:
            cursor = db.execute('''INSERT INTO run_artifacts(run_id,path,sha256,checks,remaining,size_bytes,created)
                                   VALUES(?,?,?,?,?,?,?)''', (*identity, size, time.time()))
            store._event(db, run['room'], run_id, 'artifact_verified', f'已登记核验 · {file.name} · sha256:{sha}')
            row = db.execute('SELECT * FROM run_artifacts WHERE id=?', (cursor.lastrowid,)).fetchone()
        return _receipt(row)
