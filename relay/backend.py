"""Durable parent/worker mailbox. Relay never fabricates or launches a child."""
import json
import time
import uuid
from .contract import dump, text, strings, worker_prompt

SCHEMA = '''
CREATE TABLE IF NOT EXISTS run_assignments(run_id TEXT PRIMARY KEY REFERENCES runs(id), data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS backend_requests(
 id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id), turn INTEGER NOT NULL,
 state TEXT NOT NULL, spec TEXT NOT NULL, checkpoint TEXT NOT NULL,
 input_packet TEXT NOT NULL, raw_answer TEXT NOT NULL, provider_id TEXT,
 owner TEXT, worker_id TEXT, receipt TEXT, created REAL NOT NULL, updated REAL NOT NULL,
 UNIQUE(run_id,turn));
CREATE INDEX IF NOT EXISTS backend_state ON backend_requests(state,run_id);
'''
COLUMNS = 'b.id,b.run_id,b.turn,b.state,b.spec,b.checkpoint,b.owner,b.worker_id,b.receipt,b.created,b.updated'
OPEN = ('pending','claimed','assigned')


def unpack(row):
    row = dict(row)
    for key in ('spec','checkpoint','receipt','input_packet'):
        if row.get(key) is not None: row[key] = json.loads(row[key])
    return row


class BackendQueue:
    def _reverse_help(self, run):
        return self.parent_label == 'Antigravity' and run['agent'] == 'codex'

    @staticmethod
    def _ticket(db, key):
        row = db.execute(f'SELECT {COLUMNS} FROM backend_requests b WHERE b.id=?',(key,)).fetchone()
        if row is None: raise ValueError('找不到后端请求：'+key)
        return unpack(row)

    def _pause(self, db, run, h, answer, provider_id):
        key='be_'+uuid.uuid4().hex[:12]; t=time.time(); packet=run['packet']; req=h.pop('backend_request')
        db.execute('''INSERT INTO backend_requests(id,run_id,turn,state,spec,checkpoint,input_packet,raw_answer,provider_id,created,updated)
            VALUES(?,?,?,'pending',?,?,?,?,?,?,?)''',(key,run['id'],packet.get('turn',1),dump(req),dump(h),dump(packet),answer,provider_id,t,t))
        db.execute("UPDATE runs SET state='waiting_backend',handoff=NULL,answer=?,provider_id=? WHERE id=?",(answer,provider_id,run['id']))
        self._event(db,run['room'],run['id'],'backend_requested',f'等待 {self.parent_label} 接单 · {key} · '+req['task'])

    @staticmethod
    def _history(db, key, *, with_packets=False, with_answers=False):
        columns=COLUMNS+(',b.input_packet' if with_packets else '')+(',b.raw_answer,b.provider_id' if with_answers else '')
        return [unpack(r) for r in db.execute(f'SELECT {columns} FROM backend_requests b WHERE b.run_id=? ORDER BY turn',(key,))]

    @staticmethod
    def _resume_context(history):
        return [{'request_id':h['id'],'turn':h['turn'],'checkpoint':h['checkpoint'],'request':h['spec'],
                 'worker_id':h['worker_id'],'receipt':h['receipt']} for h in history if h['state']=='resolved']

    def backend_requests(self, room, include_closed=False):
        with self.connection() as db:
            self._one(db,'rooms',room)
            where = '' if include_closed else " AND b.state IN ('pending','claimed','assigned')"
            return [unpack(row) for row in db.execute(f'''SELECT {COLUMNS} FROM backend_requests b
                JOIN runs r ON r.id=b.run_id WHERE r.room=?{where} ORDER BY b.created,b.id''',(room,))]

    def claim_backend(self, key, owner):
        owner=text(owner,'owner')
        with self.connection(True) as db:
            b=self._ticket(db,key); run=self._one(db,'runs',b['run_id']); room=self._one(db,'rooms',run['room'])
            now=b['state']=='pending'
            if now:
                db.execute("UPDATE backend_requests SET state='claimed',owner=?,updated=? WHERE id=?",(owner,time.time(),key))
                self._event(db,run['room'],run['id'],'backend_claimed',f'{self.parent_label} 已接单，尚未登记子代理 · {key}')
            elif b['owner']!=owner or b['state'] not in ('claimed','assigned'):
                raise ValueError(f"不能领取：{key} 当前为 {b['state']}，负责人 {b['owner']}")
            b=self._ticket(db,key)
            return {**b,'claimed_now':now,'prompt':worker_prompt(room,run,b,reverse=self._reverse_help(run))}

    def release_backend_claim(self,key,owner):
        with self.connection(True) as db:
            b=self._ticket(db,key)
            if b['state']=='pending': return b
            if b['state']!='claimed' or b['owner']!=owner:
                raise ValueError('只能交回自己领取、尚未绑定子代理的请求。')
            db.execute("UPDATE backend_requests SET state='pending',owner=NULL,updated=? WHERE id=?",(time.time(),key))
            r=self._one(db,'runs',b['run_id']); self._event(db,r['room'],r['id'],'backend_released',f'{self.parent_label} 交回未派出的请求 · {key}')
            return self._ticket(db,key)

    def attach_backend(self,key,owner,worker_id):
        worker_id=text(worker_id,'worker_id')
        with self.connection(True) as db:
            b=self._ticket(db,key)
            if b['owner']!=owner: raise ValueError('请使用领取此单的 owner。')
            if b['state'] in ('assigned','resolved') and b['worker_id']==worker_id: return b
            if b['state']!='claimed': raise ValueError('无法绑定子代理，当前为 '+b['state'])
            db.execute("UPDATE backend_requests SET state='assigned',worker_id=?,updated=? WHERE id=?",(worker_id,time.time(),key))
            run=self._one(db,'runs',b['run_id'])
            worker = 'Gemini 协作者' if self._reverse_help(run) else '后端子代理'
            self._event(db,run['room'],run['id'],'backend_assigned',f'已派{worker} · {worker_id} · {key}')
            return self._ticket(db,key)

    def complete_backend(self,key,owner,receipt,verification=()):
        value={'summary':text(receipt.get('summary'),'receipt.summary'),
               **{k:strings(receipt.get(k)) for k in ('changed_files','checks','remaining')},'verification':list(verification)}
        with self.connection(True) as db:
            b=self._ticket(db,key)
            if b['owner']!=owner: raise ValueError('请使用领取此单的 owner。')
            if b['state']=='resolved' and value==b['receipt']: return b
            if b['state']!='assigned': raise ValueError('后端交付未写入，当前为 '+b['state'])
            run=self._one(db,'runs',b['run_id'])
            if run['state']!='waiting_backend': raise ValueError('原工单不在等待后端。')
            db.execute("UPDATE backend_requests SET state='resolved',receipt=?,updated=? WHERE id=?",(dump(value),time.time(),key))
            db.execute("UPDATE runs SET state='queued' WHERE id=?",(run['id'],))
            sender = 'Gemini 协助' if self._reverse_help(run) else '后端'
            self._event(db,run['room'],run['id'],'backend_resolved',f'{sender}回执已送达，原工单重新排队 · {key}')
            return self._ticket(db,key)
