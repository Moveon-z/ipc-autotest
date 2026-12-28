"""Local task index. Raw files and JSONL remain the source of truth."""
import segments
import reports
import rules
from contextlib import contextmanager
from datetime import datetime
import json
import re
import sqlite3
import threading

from capture import stamp, ACTIVE, BAUDS, ALERT, SIM

STATES = ('待复核', '已确认', '误报', '暂缓')
KINDS = {'kernel panic':'内核崩溃','out of memory':'内存耗尽',
         'segmentation fault':'进程崩溃','watchdog timeout':'看门狗超时',
         'venc timeout':'编码超时','error':'错误日志','fatal':'严重错误'}


class Library:
    def __init__(self, store):
        self.store = store
        self.file = store.path / 'workbench.db'
        self.stop = threading.Event()
        self.errors = {}
        self.enqueue = None
        with self.db() as db:
            db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS options(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE IF NOT EXISTS jobs(
              id INTEGER PRIMARY KEY,event INTEGER,device TEXT,category TEXT,level TEXT,
              backend TEXT,source TEXT,state TEXT,created REAL,started REAL,finished REAL,
              attempt INTEGER DEFAULT 0,next REAL,output TEXT DEFAULT '',reason TEXT DEFAULT '',payload TEXT DEFAULT '');
            CREATE UNIQUE INDEX IF NOT EXISTS auto_once ON jobs(event) WHERE source='auto';
            CREATE INDEX IF NOT EXISTS job_state ON jobs(state,next);
            CREATE TABLE IF NOT EXISTS profiles(
              name TEXT PRIMARY KEY COLLATE NOCASE, config TEXT, archived INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS offsets(run TEXT PRIMARY KEY, pos INTEGER);
            CREATE TABLE IF NOT EXISTS marks(run TEXT,n INTEGER,pos INTEGER,PRIMARY KEY(run,n)) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS projects(name TEXT PRIMARY KEY, config TEXT);
            CREATE TABLE IF NOT EXISTS evidence(event INTEGER PRIMARY KEY,ready INTEGER);
            CREATE TABLE IF NOT EXISTS events(
              id INTEGER PRIMARY KEY,run TEXT,name TEXT,kind TEXT,signature TEXT,
              first TEXT,last TEXT,n INTEGER,hits INTEGER,status TEXT DEFAULT '待复核');
            CREATE INDEX IF NOT EXISTS groups_idx ON events(run,signature,id);
            CREATE INDEX IF NOT EXISTS recent ON events(last DESC);
            CREATE TABLE IF NOT EXISTS reviews(
              id INTEGER PRIMARY KEY,event INTEGER,at TEXT,author TEXT,status TEXT,note TEXT);
            ''')
            db.executescript(reports.DDL)
            names={col[1] for col in db.execute("PRAGMA table_info(events)")}
            for key,default in [('level','P1'),('rule',''),('revision',0)]:
                if key not in names:
                    db.execute(
                        f"ALTER TABLE events ADD COLUMN {key} DEFAULT {repr(default)}")
            db.execute("UPDATE events SET level='P0' WHERE revision=0 AND kind IN ('内存耗尽','内核崩溃','看门狗超时')")
            db.execute("UPDATE events SET level='P2' WHERE revision=0 AND kind='错误日志'")
            db.execute("CREATE INDEX IF NOT EXISTS event_match ON events(run,rule,signature,id)")
            store.rules=rules.read(db)
            reports.migrate(self,db)
            for r in sorted(store.runs.values(),key=lambda r:r.meta['started'],reverse=True):
                self.remember(db,r.meta)

    @contextmanager
    def db(self):
        db=sqlite3.connect(self.file,timeout=4)
        db.row_factory=sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def remember(self, db, m):
        config={k:m.get(k,'') for k in ('name','model','firmware','port','encoding','baud','project','hardware')}
        db.execute('INSERT OR IGNORE INTO profiles(name,config) VALUES(?,?)',
                   (m['name'],json.dumps(config)))

    def profiles(self):
        with self.db() as db:
            return [dict(json.loads(r['config']),archived=r['archived']) for r in
                    db.execute('SELECT * FROM profiles ORDER BY archived,name')]

    def edit(self, body):
        name=body['name'].strip()
        if not re.fullmatch(r'[\w. -]{1,40}',name):
            raise ValueError('设备编号格式不正确')
        with self.store.lock, self.db() as db:
            if any(r.meta['name'].casefold()==name.casefold() and r.meta['state'] in ACTIVE
                   for r in self.store.runs.values()):
                raise ValueError('该设备正在采集，请结束后修改档案')
            if 'archived' in body:
                db.execute('UPDATE profiles SET archived=? WHERE name=?',(int(bool(body['archived'])),name))
                return
            config={k:str(body[k]).strip()[:60] for k in ('model','firmware','encoding','port')}
            config.update(name=name,baud=int(body['baud']),project=str(body.get('project',''))[:60],hardware=str(body.get('hardware',''))[:60])
            if config['baud'] not in BAUDS or config['encoding'] not in ('utf-8','gb18030') or not config['port']:
                raise ValueError('请检查串口配置')
            if config['port'] in SIM and not self.store.dev:
                raise ValueError('当前未启用开发模式，不支持模拟串口')
            if body.get('editing'):
                db.execute('UPDATE profiles SET config=? WHERE name=?',(json.dumps(config),name))
            else:
                if db.execute('SELECT 1 FROM profiles WHERE name=?',(name,)).fetchone():
                    raise ValueError('设备已登记，请查看已有或已归档设备')
                db.execute('INSERT INTO profiles(name,config) VALUES(?,?)',(name,json.dumps(config)))

    def index_batch(self, db, run):
        m=run.snapshot()
        rid=m['id']
        row=db.execute('SELECT pos FROM offsets WHERE run=?',(rid,)).fetchone()
        pos=row[0] if row else 0
        if pos>=m['offset']:
            return False
        rows=[]
        marks=[]
        for end,raw in segments.lines(run.path,pos,m['offset']):
            item=json.loads(raw)
            if item[0]%256==1:
                marks.append((rid,item[0],pos))
            rows.append(item)
            pos=end
            if len(rows)>=2000:
                break
        with db:
            db.executemany('INSERT OR REPLACE INTO marks VALUES(?,?,?)',marks)
            for n,ts,line,alarm in rows:
                if not alarm:
                    continue
                rule=run.matcher.match(line)
                if not rule:
                    raise ValueError('异常标记与规则快照不符')
                legacy='ruleSet' not in m
                name=rule['name']
                if legacy:
                    matches={hit.group().lower() for hit in ALERT.finditer(line)}
                    name=next((title for key,title in KINDS.items() if key in matches),'异常日志')
                key='' if legacy else rule['id']
                revision=m.get('ruleSet',{}).get('version',0)
                sig=re.sub(r'\d+','#',line.lower())[:256]
                prev=db.execute('SELECT id,first,hits FROM events WHERE run=? AND rule=? AND signature=? ORDER BY id DESC LIMIT 1',
                                (rid,key,sig)).fetchone()
                if prev and 0 <= (datetime.fromisoformat(ts)-datetime.fromisoformat(prev['first'])).total_seconds() < rule['window']:
                    eid=prev['id']
                    hits=prev['hits']+1
                    db.execute('UPDATE events SET last=?,hits=? WHERE id=?',(ts,hits,eid))
                else:
                    hits=1
                    eid=db.execute('INSERT INTO events(run,name,kind,signature,first,last,n,hits,level,rule,revision) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                                   (rid,m['name'],name,sig,ts,ts,n,hits,rule['level'],key,revision)).lastrowid
                if self.enqueue and not legacy and rule['wake'] and hits==rule['threshold']:
                    self.enqueue(db,eid,m,rule,ts)
            db.execute('INSERT OR REPLACE INTO offsets VALUES(?,?)',(rid,pos))
        return pos<m['offset']

    def search(self,db,q):
        rid=q['run']
        run=self.store.runs[rid]
        m=run.snapshot()
        offset=max(0,int(q.get('offset',0)))
        term=q.get('term','').casefold()
        low,high=q.get('from',''),q.get('to','')
        start=max(1,int(q.get('start',1)))
        stop=int(q.get('end',2**63-1))
        if q.get('around'):
            center=int(q['around'])
            start,stop=max(1,center-10),center+10
        if not (low or high or term or q.get('alarm')):
            start+=offset
            offset=0
        mark=db.execute('SELECT pos FROM marks WHERE run=? AND n<=? ORDER BY n DESC LIMIT 1',(rid,start)).fetchone()
        for _,raw in segments.lines(run.path,mark[0] if mark else 0,m['offset']):
            n,ts,line,alarm=json.loads(raw)
            if n>stop:
                break
            if n<start or (term and term not in line.casefold()) or (q.get('alarm') and not alarm):
                continue
            if (low and ts[:16]<low) or (high and ts[:16]>high):
                continue
            if offset:
                offset-=1
                continue
            yield dict(n=n,ts=ts,line=line,alarm=alarm)

    def protect(self,db,run):
        m=run.snapshot()
        before,after=m.get('before',50),m.get('after',50)
        pending=db.execute("""SELECT e.* FROM events e LEFT JOIN evidence v ON v.event=e.id
            WHERE e.run=? AND (v.event IS NULL OR (v.ready=0 AND (e.n+?<=? OR ?)))""",
            (m['id'],after,m.get('lines',0),m['state'] not in ACTIVE)).fetchall()
        for event in pending:
            folder=self.store.path/'incidents'/m['id']
            folder.mkdir(parents=True,exist_ok=True)
            target=folder/(str(event['n'])+'.json')
            rows=list(self.search(db,dict(run=m['id'],start=event['n']-before,end=event['n']+after)))
            if not rows:
                raise ValueError('异常现场缺失')
            ready=rows[-1]['n']>=event['n']+after or m['state'] not in ACTIVE
            data=dict(run=m['id'],device=m['name'],line=event['n'],kind=event['kind'],level=event['level'],revision=event['revision'],
                      complete=rows[-1]['n']>=event['n']+after and event['n']>before,rows=rows)
            tmp=target.with_suffix('.tmp')
            tmp.write_text(json.dumps(data,ensure_ascii=False),encoding='utf8')
            tmp.replace(target)
            with db:
                db.execute('INSERT OR REPLACE INTO evidence VALUES(?,?)',(event['id'],int(ready)))

    def sync(self):
        with self.store.lock:
            runs=list(self.store.runs.values())
        more=False
        with self.db() as db:
            for r in runs:
                try:
                    more=self.index_batch(db,r) or more
                    self.protect(db,r)
                    self.errors.pop(r.meta['id'],None)
                except (OSError,ValueError,sqlite3.Error) as exc:
                    self.errors[r.meta['id']]=str(exc)
        return more

    def worker(self):
        while not self.stop.is_set():
            try:
                delay=.05 if self.sync() else .8
                self.errors.pop('index',None)
            except Exception as exc:
                self.errors['index']=str(exc)
                delay=2
            self.stop.wait(delay)

    def review(self, body):
        status=body['status']
        author=body['author'].strip()
        if status not in STATES or not author or len(author)>40:
            raise ValueError('请填写复核人并选择状态')
        with self.db() as db:
            if not db.execute('UPDATE events SET status=? WHERE id=?',(status,body['id'])).rowcount:
                raise ValueError('找不到该事件')
            db.execute('INSERT INTO reviews(event,at,author,status,note) VALUES(?,?,?,?,?)',
                       (body['id'],stamp(),author,status,body['note'].strip()[:1000]))

    def query(self, page, q):
        with self.db() as db:
            if page=='history':
                return [dict(r) for r in db.execute('SELECT * FROM reviews WHERE event=? ORDER BY id DESC',(q['id'],))]
            conditions=[]
            args=[]
            if page=='events':
                table='events'
                cols='id,run,name,kind,first,last,n,hits,status,level,rule,revision,(SELECT count(*) FROM reports WHERE event=events.id) reports'
                order='last DESC,id DESC'
                for key in ('name','status','run','level'):
                    if q.get(key):
                        conditions.append(key+'=?')
                        args.append(q[key])
                if q.get('term'):
                    conditions.append("instr(lower(name||' '||kind||' '||signature),lower(?))>0")
                    args.append(q['term'][:100])
                if q.get('from'):
                    conditions.append('substr(last,1,10)>=?')
                    args.append(q['from'][:10])
                if q.get('to'):
                    conditions.append('substr(last,1,10)<=?')
                    args.append(q['to'][:10])
                if q.get('hideFalse')=='1':
                    conditions.append("status!='误报'")
                if q.get('source') in ('sim','real'):
                    want=q['source']=='sim'
                    with self.store.lock:
                        matched=[rid for rid,r in self.store.runs.items() if bool(r.snapshot().get('sim'))==want]
                    if not matched:
                        return dict(rows=[],more=False,limit=30)
                    conditions.append('run IN ('+','.join('?' for _ in matched)+')')
                    args.extend(matched)
            else:
                from itertools import islice
                rows=list(islice(self.search(db,q),101))
                return dict(rows=rows[:100],more=len(rows)>100,limit=100)
            where=' WHERE '+' AND '.join(conditions) if conditions else ''
            offset=max(0,int(q.get('offset',0)))
            limit=30 if page=='events' else 100
            rows=db.execute(f'SELECT {cols} FROM {table}{where} ORDER BY {order} LIMIT ? OFFSET ?',
                            (*args,limit+1,offset)).fetchall()
            return dict(rows=[dict(r) for r in rows[:limit]],more=len(rows)>limit,limit=limit)
