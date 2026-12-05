"""Local materialized transcript; SQLite is authoritative, Markdown is a rebuildable view."""
import os
import uuid
import time
from .contract import text
from .artifacts import SCHEMA as ARTIFACT_SCHEMA

SCHEMA = ARTIFACT_SCHEMA + '''
CREATE TABLE IF NOT EXISTS run_liaisons(run_id TEXT PRIMARY KEY REFERENCES runs(id), native_id TEXT NOT NULL, nickname TEXT, model TEXT);
CREATE TABLE IF NOT EXISTS transcript_exports(run_id TEXT PRIMARY KEY REFERENCES runs(id), revision TEXT NOT NULL);
'''

# Increment when changing the public Markdown layout; read_run then regenerates old snapshots.
FORMAT_REVISION = 'native-2'

class Tracking:
    def _transcript_path(self,key):
        # Called only after looking up the key in this database.
        return self.folder / 'transcripts' / (key+'.md')

    def _tracking(self,db,key):
        row = db.execute('SELECT requested,reported,effort FROM run_models WHERE run_id=?',(key,)).fetchone()
        requested,reported,effort = row or (None,None,None)
        row = db.execute('SELECT run_id,native_id,nickname,model FROM run_liaisons WHERE run_id=?',(key,)).fetchone()
        liaison = dict(row) if row else None
        if liaison and liaison['model'] is None: del liaison['model']
        return {'liaison':liaison,'requested_model':requested,'reported_model':reported,'reasoning_effort':effort,'transcript_path':str(self._transcript_path(key))}

    def bind_liaison(self,key,native_id,nickname=None,model=None):
        native_id = text(native_id,'native_id')
        if nickname is not None: nickname=text(nickname,'nickname')
        if model is not None: model=text(model,'model')
        with self.connection(True) as db:
            run=self._one(db,'runs',key); old=self._tracking(db,key)['liaison']
            if old and (old['native_id']!=native_id or any(new and old.get(k) and old[k]!=new for k,new in [('nickname',nickname),('model',model)])):
                raise ValueError('联络员身份与原绑定冲突')
            if old is None or (nickname and not old.get('nickname')) or (model and not old.get('model')):
                db.execute('INSERT INTO run_liaisons VALUES(?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET nickname=coalesce(nickname,excluded.nickname),model=coalesce(model,excluded.model)',(key,native_id,nickname,model))
                self._event(db,run['room'],key,'liaison_updated' if old else 'liaison_bound','联络员 · '+native_id)
            return self._tracking(db,key)['liaison']

    def compact(self,key):
        with self.connection() as db:
            db.execute('BEGIN')
            row=db.execute('''SELECT id,room,agent,state,error_code,error,substr(json_extract(handoff,'$.summary'),1,400) AS summary,
                         json_extract(packet,'$.turn_timeout_seconds') AS turn_timeout_seconds,
                         json_extract(packet,'$.turn_started_at') AS turn_started_at,
                         (SELECT at FROM events WHERE run=runs.id AND kind IN ('activity','model','public_text') ORDER BY id DESC LIMIT 1) AS last_activity_at,
                         (SELECT COUNT(*) FROM run_artifacts WHERE run_id=runs.id) AS artifact_count,
                         (SELECT id FROM backend_requests WHERE run_id=runs.id AND state IN ('pending','claimed','assigned') ORDER BY turn DESC LIMIT 1) AS request_id,
                         (SELECT substr(message,1,180) FROM events WHERE run=runs.id ORDER BY id DESC LIMIT 1) AS latest_event
                         FROM runs WHERE id=?''',(key,)).fetchone()
            if row is None: raise ValueError('找不到运行: '+key)
            elapsed = max(0, int(time.time()-row['turn_started_at'])) if row['turn_started_at'] is not None and row['state'] in ('running','cancelling') else None
            return {**dict(row), 'turn_elapsed_seconds': elapsed, **self._tracking(db,key), 'feedback_counts': self._feedback_counts(db,key)}

    def ensure_transcript(self,key):
        from .transcript_view import render
        # Ordinary status reads do not require a writer lock or rebuild the Markdown.
        path = self._transcript_path(key)
        def freshness(db):
            row = db.execute('''SELECT (SELECT MAX(id) FROM events WHERE run=r.id),
                (SELECT revision FROM transcript_exports WHERE run_id=r.id) FROM runs r WHERE id=?''',(key,)).fetchone()
            if row is None: raise ValueError('找不到运行: '+key)
            revision = f'{FORMAT_REVISION}:{row[0] or 0}'
            return revision, row[1]==revision and path.is_file()
        with self.connection() as db:
            if freshness(db)[1]: return str(path)
        # Two MCP clients may race on a write: recheck under the publication lock.
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            revision, current = freshness(db)
            if current: return str(path)
            run=self._detail(db,key,True,True)
            events=[dict(e) for e in db.execute('SELECT id,at,kind,message FROM events WHERE run=? ORDER BY id',(key,))]
            md=render({'run':run,'events':events})
            path.parent.mkdir(exist_ok=True)
            tmp=path.with_suffix('.'+uuid.uuid4().hex+'.tmp')
            try:
                tmp.write_text(md,encoding='utf-8'); os.replace(tmp,path)
            finally:
                tmp.unlink(missing_ok=True)
            db.execute('INSERT OR REPLACE INTO transcript_exports VALUES(?,?)',(key,revision))
            return str(path)
