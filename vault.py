"""Local retention, migration, and portable data packages."""
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime
from contextlib import closing
from capture import Store, ACTIVE, ROOT, stamp, BAUDS, ALERT
from library import Library, STATES
import segments
import reports
import rules

MB=1024**2
DEFAULT=dict(segmentMB=64,daily=True,warnGB=10,reserveMB=512,before=50,after=50,
             packDays=30,keepDays=90,autoPack=False,autoClean=False,autoBackup=False,
             backupDays=7,backupPath='')
LIMITS=dict(segmentMB=(1,2048),warnGB=(1,100000),reserveMB=(32,1024000),
            before=(0,2000),after=(0,2000),packDays=(1,3650),keepDays=(1,36500),backupDays=(1,365))
ID=re.compile(r'\d{8}-\d{6}-[a-f0-9]{10}')
PACKAGE=re.compile(r'ipc-(backup|task)-[0-9-]+-[a-f0-9]{8}\.zip')


def atomic(path,data):
    temp=path.with_suffix('.tmp')
    temp.write_text(json.dumps(data,ensure_ascii=False),encoding='utf8')
    temp.replace(path)


def validate(data):
    out=DEFAULT.copy()
    for key,default in out.items():
        v=data.get(key,default)
        if key in LIMITS:
            lo,hi=LIMITS[key]
            if type(v)!=int or not lo<=v<=hi:
                raise ValueError(f'{key} 需要填写 {lo} 到 {hi} 的整数')
        elif type(v)!=type(default):
            raise ValueError('配置类型不符')
        out[key]=v
    if out['keepDays']<=out['packDays'] or out['reserveMB']>=out['warnGB']*1024:
        raise ValueError('保留天数应大于压缩天数，停采阈值应小于告警阈值')
    return out


def location(explicit):
    if explicit:
        folder=explicit.resolve()
        pointer=folder.parent/('.'+folder.name+'-location.json')
    else:
        base=Path(os.environ['LOCALAPPDATA']) if os.name=='nt' else Path.home()/'Library'/'Application Support'
        pointer=base/'IPC-AutoTest'/'location.json'
        folder=ROOT/'data' if (ROOT/'data').exists() else pointer.parent/'data'
    if pointer.exists():
        folder=Path(json.loads(pointer.read_text(encoding='utf8'))['path'])
        if not (folder/'workbench.db').is_file():
            raise ValueError('数据盘未就绪，请重新连接后再启动：'+str(folder))
    return folder,pointer


def directory(text):
    p=Path(text.strip()).expanduser()
    if not p.is_absolute() or str(p).startswith(('\\\\','//')):
        raise ValueError('请选择本机绝对路径')
    p=p.resolve()
    if p==Path(p.anchor):
        raise ValueError('请使用磁盘下的独立文件夹')
    return p


def usage(folder):
    return sum(f.stat().st_size for f in folder.rglob('*') if f.is_file() and not f.is_symlink())


def unique():
    return time.strftime('%Y%m%d-%H%M%S-')+uuid.uuid4().hex[:8]


def ensure_complete(r):
    m=r.snapshot()
    if m['state'] in ACTIVE:
        raise ValueError('请先结束采集')
    if not ID.fullmatch(m['id']):
        raise ValueError('任务编号无效')
    for kind,key in [('raw','bytes'),('lines','offset')]:
        if sum(segments.size(f) for f in segments.files(r.path,kind))!=m[key]:
            raise ValueError(m['id']+' 日志长度不一致，已停止操作')


def project(data):
    result={k:str(data.get(k,'')).strip()[:60] for k in ('name','model','hardware','firmware')}
    result['notes']=str(data.get('notes','')).strip()[:1000]
    if not result['name']:
        raise ValueError('请填写项目名称')
    return result


class Vault:
    def __init__(self,server,pointer):
        self.server=server
        self.pointer=pointer
        self.lock=threading.RLock()
        self.shutdown=threading.Event()
        self.maintenance=''
        self.auto_error=''
        self.last_check=0
        self.install(server.store,server.library)

    @property
    def store(self):
        return self.server.store

    @property
    def lib(self):
        return self.server.library

    @property
    def root(self):
        return self.store.path

    @property
    def backups(self):
        return Path(self.policy['backupPath']) if self.policy['backupPath'] else self.root/'backups'

    def install(self,store,lib):
        settings=store.path/'policy.json'
        policy=validate(json.loads(settings.read_text(encoding='utf8')) if settings.exists() else {})
        self.policy=store.policy=policy
        self.server.store,self.server.library=store,lib
        store.space_check=lambda:self.space()['critical']
        if hasattr(self,'dispatcher'):
            self.dispatcher.attach()

    def switch(self,folder):
        store=Store(folder,dev=self.store.dev)
        lib=Library(store)
        if store.warnings:
            raise ValueError('目标目录校验失败')
        self.pointer.parent.mkdir(parents=True,exist_ok=True)
        atomic(self.pointer,{'path':str(folder)})
        self.install(store,lib)

    def save(self,policy):
        config=validate(policy)
        if config['backupPath']:
            folder=directory(config['backupPath'])
            if folder==self.root or self.root in folder.parents:
                raise ValueError('外部备份目录应位于数据目录之外，使用默认目录请留空')
            folder.mkdir(parents=True,exist_ok=True)
            with tempfile.TemporaryFile(dir=folder):
                pass
            config['backupPath']=str(folder)
        atomic(self.root/'policy.json',config)
        self.store.policy=self.policy=config
        self.last_check=0

    def idle(self):
        return not any(r.snapshot()['state'] in ACTIVE for r in self.store.runs.values())

    def space(self):
        disk=shutil.disk_usage(self.root)
        return dict(total=disk.total,free=disk.free,low=disk.free<self.policy['warnGB']*1024*MB,
                    critical=disk.free<=self.policy['reserveMB']*MB)

    def warnings(self):
        disk=self.space()
        msg=[]
        if disk['low']:
            msg.append('磁盘剩余 %.2f GiB，'% (disk['free']/1024**3)+
                       ('已达到停采阈值，请释放空间' if disk['critical'] else '请检查存储空间'))
        if self.auto_error:
            msg.append(self.auto_error)
        if self.maintenance:
            msg.append(self.maintenance)
        return msg

    def projects(self):
        with self.lib.db() as db:
            return [json.loads(r[0]) for r in db.execute('SELECT config FROM projects ORDER BY name')]

    def details(self):
        rows=[]
        now=time.time()
        for run in self.store.runs.values():
            m=run.snapshot()
            parts=segments.files(run.path,'raw')+segments.files(run.path,'lines')
            packed=bool(parts) and all(f.suffix=='.gz' for f in parts)
            age=int((now-datetime.fromisoformat(m['ended']).timestamp())//86400) if m['ended'] else 0
            finished=m['state']=='done'
            protected=bool(m['alerts'] or m.get('pinned') or not finished)
            rows.append(dict(id=m['id'],size=sum(f.stat().st_size for f in parts),parts=len(segments.files(run.path,'raw')),
                             packed=packed,age=age,protected=protected,canPack=finished and not packed,
                             eligible=not protected and age>=self.policy['keepDays']))
        return rows

    def packages(self):
        return [dict(name=f.name,size=f.stat().st_size) for f in sorted(self.backups.glob('ipc-*.zip'),key=lambda p:p.stat().st_mtime_ns,reverse=True)
                if PACKAGE.fullmatch(f.name) and f.is_file() and not f.is_symlink()]

    def info(self):
        return dict(root=str(self.root),backup=str(self.backups),settings=self.policy,space=self.space(),
                    tasks=self.details(),packages=self.packages(),projects=self.projects(),
                    db=self.lib.file.stat().st_size,evidence=usage(self.root/'incidents'),
                    idle=self.idle(),notice=self.maintenance)

    def sync(self):
        while self.lib.sync():
            pass
        if self.lib.errors or self.store.warnings:
            raise ValueError('有索引或任务错误，请排查后再操作')

    def migrate(self,text):
        dest=directory(text)
        if self.root==dest or self.root in dest.parents or dest in self.root.parents:
            raise ValueError('新旧目录不能相同或相互嵌套')
        if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
            raise ValueError('请指定新建或空文件夹，不会覆盖已有文件')
        dest.mkdir(parents=True,exist_ok=True)
        if shutil.disk_usage(dest).free<usage(self.root)+self.policy['reserveMB']*MB:
            raise ValueError('新目录磁盘空间不足')
        for f in self.root.iterdir():
            if f.is_symlink() or f.name.startswith('workbench.db'):
                continue
            if f.is_dir() and (f.name in ('incidents','backups','reports') or f.name in self.store.runs):
                shutil.copytree(f,dest/f.name,ignore=lambda d,names:[n for n in names if (Path(d)/n).is_symlink()])
            elif f.name=='policy.json':
                shutil.copy2(f,dest/f.name)
        with self.lib.db() as src,closing(sqlite3.connect(dest/'workbench.db')) as db:
            src.backup(db)
            if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok':
                raise ValueError('数据库校验失败')
        clone=Store(dest)
        if set(clone.runs)!=set(self.store.runs):
            raise ValueError('迁移任务不完整')
        for r in clone.runs.values():
            ensure_complete(r)
        def digest(file):
            result=hashlib.sha256()
            with file.open('rb') as stream:
                for block in iter(lambda:stream.read(MB),b''):
                    result.update(block)
            return result.digest()
        for f in dest.rglob('*'):
            if f.is_file() and not f.name.startswith('workbench.db'):
                if digest(f)!=digest(self.root/f.relative_to(dest)):
                    raise ValueError('迁移文件校验失败：'+f.name)
        self.switch(dest)

    def bundle(self,rid=None):
        self.backups.mkdir(parents=True,exist_ok=True)
        if shutil.disk_usage(self.backups).free<self.policy['reserveMB']*MB:
            raise ValueError('备份磁盘低于停采线，请选择其他磁盘')
        dest=self.backups/('ipc-'+('task-' if rid else 'backup-')+unique()+'.zip')
        runs=[self.store.runs[rid]] if rid else list(self.store.runs.values())
        manifest=dict(format='ipc-05',scope='task' if rid else 'backup',settings=self.policy,ruleSet=self.store.rules,
                      projects=self.projects(),profiles=[] if rid else self.lib.profiles(),tasks=[])
        temp=dest.with_suffix('.part')
        try:
            with self.lib.db() as db,zipfile.ZipFile(temp,'x',zipfile.ZIP_DEFLATED,allowZip64=True) as z:
                reports.export_records(db,z,rid)
                if not rid:
                    from dispatch import config
                    settings=config(db,self.store.dev)
                    manifest['dispatcher']=dict(settings,enabled=False,path='')
                    with z.open('jobs.jsonl','w',force_zip64=True) as stream:
                        for row in db.execute('''SELECT j.id,j.device,j.category,j.level,j.backend,j.source,j.state,
                            j.created,j.started,j.finished,j.attempt,j.output,j.reason,e.run,e.n
                            FROM jobs j LEFT JOIN events e ON e.id=j.event ORDER BY j.id'''):
                            stream.write((json.dumps(dict(row),ensure_ascii=False)+'\n').encode())
                for r in runs:
                    ensure_complete(r)
                    key=r.meta['id']
                    reviews=[dict(row) for row in db.execute('''SELECT e.n,r.at,r.status,r.note,r.author
                        FROM events e JOIN reviews r ON e.id=r.event WHERE e.run=? ORDER BY r.id''',(key,))]
                    manifest['tasks'].append(dict(meta=r.snapshot(),reviews=reviews))
                    for kind in ('raw','lines'):
                        for f in segments.files(r.path,kind):
                            # Portable packages always contain plain segments, compressed once by ZIP.
                            name=f.name.removesuffix('.gz')
                            with z.open(key+'/'+name,'w',force_zip64=True) as out, (gzip.open(f,'rb') if f.suffix=='.gz' else f.open('rb')) as src:
                                for buf in iter(lambda:src.read(MB),b''):
                                    if shutil.disk_usage(dest.parent).free<=self.policy['reserveMB']*MB:
                                        raise ValueError('备份空间不足')
                                    out.write(buf)
                    for f in (self.root/'incidents'/key).glob('*.json'):
                        if f.stem.isdigit() and not f.is_symlink():
                            z.write(f,'incidents/'+key+'/'+f.name)
                z.writestr('manifest.json',json.dumps(manifest,ensure_ascii=False))
            with zipfile.ZipFile(temp) as z:
                if z.testzip():
                    raise ValueError('备份校验未通过')
            temp.replace(dest)
        finally:
            temp.unlink(missing_ok=True)
        return dest.name

    def package(self,name):
        f=self.backups/name
        if not PACKAGE.fullmatch(name) or f.is_symlink() or not f.is_file():
            raise ValueError('备份文件不存在')
        return f

    def unpack(self,path,restore):
        parent=self.root.parent if restore else self.root
        with tempfile.TemporaryDirectory(dir=parent,prefix='.ipc-') as tmp, zipfile.ZipFile(path) as z:
            work=Path(tmp)/'staging'
            work.mkdir()
            if z.getinfo('manifest.json').file_size>32*MB:
                raise ValueError('清单过大')
            info=json.loads(z.read('manifest.json'))
            if info['format']!='ipc-05' or info['scope']!=('backup' if restore else 'task'):
                raise ValueError('请选择对应的工作台任务包或完整备份')
            if not restore and len(info['tasks'])!=1:
                raise ValueError('仅可导入单个任务')
            if sum(i.file_size for i in z.infolist())>shutil.disk_usage(parent).free-self.policy['reserveMB']*MB:
                raise ValueError('解压空间不足')
            expected={}
            for item in info['tasks']:
                m=item['meta']
                key=m['id']
                if not ID.fullmatch(key) or key in expected or (not restore and key in self.store.runs):
                    raise ValueError('任务编号无效或已存在，未覆盖')
                if m['state'] not in ('done','failed') or m['encoding'] not in ('utf-8','gb18030') or m['baud'] not in BAUDS:
                    raise ValueError('任务参数无效')
                if not all(isinstance(m[k],str) for k in ('name','port','model','firmware','started','ended','last','error')):
                    raise ValueError('任务信息不完整')
                datetime.fromisoformat(m['ended'])
                datetime.fromisoformat(m['started'])
                for k in ('before','after'):
                    if not 0<=m.get(k,50)<=2000:
                        raise ValueError('现场范围无效')
                expected[key]=item
                (work/key).mkdir()
                atomic(work/key/'meta.json',m)
            for entry in z.infolist():
                name=entry.filename
                if name in ('manifest.json','jobs.jsonl','reports.jsonl'):
                    continue
                bits=name.split('/')
                if len(bits)==3 and bits[0]=='incidents' and bits[1] in expected and re.fullmatch(r'\d+\.json',bits[2]):
                    # Recreate evidence from validated originals below.
                    continue
                if len(bits)!=2 or bits[0] not in expected or not segments.PART.fullmatch(bits[1]) or name.endswith('.gz'):
                    raise ValueError('文件清单不符合要求')
                with z.open(entry) as src,(work/bits[0]/bits[1]).open('xb') as out:
                    shutil.copyfileobj(src,out,MB)
            staged=Store(work)
            if set(staged.runs)!=set(expected):
                raise ValueError('恢复任务不完整')
            for r in staged.runs.values():
                ensure_complete(r)
                count=alarms=0
                for _,raw in segments.lines(r.path,0,r.meta['offset']):
                    n,ts,line,alarm=json.loads(raw)
                    datetime.fromisoformat(ts)
                    count+=1
                    if n!=count or not isinstance(line,str) or not isinstance(alarm,bool) or alarm!=bool(r.matcher.match(line)):
                        raise ValueError('日志内容校验失败')
                    alarms+=int(alarm)
                if count!=r.meta['lines'] or alarms!=r.meta['alerts']:
                    raise ValueError('任务计数不匹配')
            lib=Library(staged)
            while lib.sync():
                pass
            if lib.errors:
                raise ValueError('导入索引失败')
            with lib.db() as db:
                if restore and 'ruleSet' in info:
                    configuration=info['ruleSet']
                    rules.validate(configuration['items'])
                    if type(configuration['version'])!=int:
                        raise ValueError('无效规则版本')
                    db.execute("INSERT OR REPLACE INTO options VALUES('rules',?)",(json.dumps(configuration),))
                jobmap={}
                if restore and 'dispatcher' in info:
                    from dispatch import validate as validate_agent
                    settings=validate_agent(dict(info['dispatcher'],enabled=False,path=''))
                    db.execute("INSERT OR REPLACE INTO options VALUES('agent',?)",(json.dumps(settings),))
                    with z.open('jobs.jsonl') as stream:
                        for raw in stream:
                            job=json.loads(raw)
                            event=db.execute('SELECT id FROM events WHERE run=? AND n=?',(job['run'],job['n'])).fetchone()
                            if job['state'] not in ('done','failed','cancelled','skipped'):
                                job.update(state='cancelled',reason='恢复时不自动重新提交')
                            columns='device,category,level,backend,source,state,created,started,finished,attempt,output,reason'
                            restored_job=db.execute('INSERT INTO jobs(event,'+columns+') VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                (event[0] if event else None,*(job[k] for k in columns.split(','))))
                            if 'id' in job:
                                jobmap[job['id']]=restored_job.lastrowid
                reports.import_records(db,z,jobmap)
                reports.migrate(lib,db)
                for p in info['profiles']:
                    if not restore:
                        break
                    if p['encoding'] not in ('utf-8','gb18030') or p['baud'] not in BAUDS or not isinstance(p['port'],str):
                        raise ValueError('设备配置异常')
                    db.execute('INSERT OR REPLACE INTO profiles VALUES(?,?,?)',(p['name'],json.dumps(p),int(p.get('archived',0))))
                for record in info['projects']:
                    pr=project(record)
                    db.execute('INSERT OR REPLACE INTO projects VALUES(?,?)',(pr['name'],json.dumps(pr)))
                for key,item in expected.items():
                    for review in item['reviews']:
                        eid=db.execute('SELECT id FROM events WHERE run=? AND n=?',(key,review['n'])).fetchone()
                        if not eid or review['status'] not in STATES:
                            raise ValueError('复核记录校验失败')
                        db.execute('UPDATE events SET status=? WHERE id=?',(review['status'],eid[0]))
                        db.execute('INSERT INTO reviews(event,at,author,status,note) VALUES(?,?,?,?,?)',
                                   (eid[0],review['at'],review['author'],review['status'],review['note']))
            if restore:
                cfg=validate(info['settings'])
                cfg.update(backupPath=self.policy['backupPath'],autoClean=False,autoBackup=False,autoPack=False)
                atomic(work/'policy.json',cfg)
                dest=parent/('restored-'+unique())
                work.rename(dest)
                self.switch(dest)
            else:
                key=next(iter(expected))
                dest=self.root/key
                if dest.exists():
                    raise ValueError('已有同名任务文件')
                (work/key).rename(dest)
                try:
                    with self.lib.db() as db,lib.db() as src:
                        self.lib.remember(db,expected[key]['meta'])
                        for row in src.execute('SELECT * FROM projects'):
                            if row[0]==expected[key]['meta'].get('project'):
                                db.execute('INSERT OR IGNORE INTO projects VALUES(?,?)',tuple(row))
                        run=Store(self.root,dev=self.store.dev).runs[key]
                        for row in src.execute('SELECT * FROM events'):
                            eid=db.execute('INSERT INTO events(run,name,kind,signature,first,last,n,hits,status,level,rule,revision) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',tuple(row)[1:]).lastrowid
                            for report in src.execute('SELECT document,notes FROM reports WHERE event=?',(row[0],)):
                                reports.insert(db,None,eid,json.loads(report[0]),json.loads(report[1]))
                            for rev in src.execute('SELECT at,author,status,note FROM reviews WHERE event=?',(row[0],)):
                                db.execute('INSERT INTO reviews(event,at,author,status,note) VALUES(?,?,?,?,?)',(eid,*rev))
                        for table in ('offsets','marks'):
                            for row in src.execute('SELECT * FROM '+table):
                                db.execute('INSERT INTO '+table+' VALUES('+','.join('?' for _ in row)+')',tuple(row))
                    self.store.runs[key]=run
                except Exception:
                    dest.rename(work/key)
                    raise
                self.lib.sync()

    def clean(self,ids):
        candidates={row['id'] for row in self.details() if row['eligible']}
        if not set(ids)<=candidates:
            raise ValueError('候选任务状态已改变，请刷新预览')
        for key in ids:
            r=self.store.runs[key]
            ensure_complete(r)
            if any(f.is_symlink() or not (f.name=='meta.json' or segments.PART.fullmatch(f.name)) for f in r.path.iterdir()):
                raise ValueError('存在非日志文件，已跳过')
            if (self.root/'incidents'/key).exists():
                raise ValueError('任务包含现场文件，不能清理')
            with self.lib.db() as db:
                if db.execute('SELECT 1 FROM events WHERE run=?',(key,)).fetchone():
                    raise ValueError('任务包含异常，不能清理')
                db.execute('DELETE FROM offsets WHERE run=?',(key,))
                db.execute('DELETE FROM marks WHERE run=?',(key,))
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='logs'").fetchone():
                    db.execute('DELETE FROM logs WHERE run=?',(key,))
                tomb=self.root/('.purge-'+key)
                r.path.rename(tomb)
            del self.store.runs[key]
            shutil.rmtree(tomb)

    def delete_preview(self,ids):
        uniq=list(dict.fromkeys(ids))
        if not uniq:
            raise ValueError('请选择要删除的任务')
        items=[]
        with self.lib.db() as db:
            for key in uniq:
                r=self.store.runs.get(key)
                if not r:
                    raise ValueError('找不到任务：'+str(key))
                m=r.snapshot()
                if m['state'] in ACTIVE:
                    raise ValueError(f'任务 {m["name"]} 正在采集，请先结束采集')
                if db.execute("""SELECT 1 FROM jobs j JOIN events e ON e.id=j.event
                    WHERE e.run=? AND j.state IN ('queued','running','retry')""",(key,)).fetchone():
                    raise ValueError(f'任务 {m["name"]} 有正在处理的 Agent 任务，请先等待完成或取消')
                events=db.execute('SELECT count(*) FROM events WHERE run=?',(key,)).fetchone()[0]
                reps=db.execute('SELECT count(*) FROM reports r JOIN events e ON e.id=r.event WHERE e.run=?',(key,)).fetchone()[0]
                parts=segments.files(r.path,'raw')+segments.files(r.path,'lines')
                size=sum(f.stat().st_size for f in parts)
                guarded=(not m.get('sim')) and bool(events or m.get('alerts') or m.get('pinned') or reps)
                items.append(dict(id=key,name=m['name'],started=m['started'],sim=bool(m.get('sim')),
                                  state=m['state'],events=events,reports=reps,size=size,
                                  pinned=bool(m.get('pinned')),guarded=guarded))
        return dict(items=items,events=sum(i['events'] for i in items),reports=sum(i['reports'] for i in items),
                    size=sum(i['size'] for i in items),guarded=any(i['guarded'] for i in items))

    def delete_runs(self,ids,force=False):
        summary=self.delete_preview(ids)
        if summary['guarded'] and not force:
            raise ValueError('所选包含含异常、报告或已保护的实机任务，请勾选二次确认后再删除')
        uids=[]
        tombs=[]
        with self.store.lock:
            with self.lib.db() as db:
                for item in summary['items']:
                    key=item['id']
                    r=self.store.runs[key]
                    if r.snapshot()['state'] in ACTIVE:
                        raise ValueError('任务正在采集，无法删除')
                    if r.path.parent!=self.root or r.path.is_symlink():
                        raise ValueError('任务路径无效')
                    eids=[row[0] for row in db.execute('SELECT id FROM events WHERE run=?',(key,)).fetchall()]
                    if eids:
                        marks=','.join('?' for _ in eids)
                        uids.extend(row[0] for row in db.execute(f'SELECT uid FROM reports WHERE event IN ({marks})',eids).fetchall())
                        db.execute(f'DELETE FROM reports WHERE event IN ({marks})',eids)
                        db.execute(f'DELETE FROM jobs WHERE event IN ({marks})',eids)
                        db.execute(f'DELETE FROM reviews WHERE event IN ({marks})',eids)
                        db.execute(f'DELETE FROM evidence WHERE event IN ({marks})',eids)
                        db.execute(f'DELETE FROM events WHERE id IN ({marks})',eids)
                    db.execute('DELETE FROM offsets WHERE run=?',(key,))
                    db.execute('DELETE FROM marks WHERE run=?',(key,))
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='logs'").fetchone():
                        db.execute('DELETE FROM logs WHERE run=?',(key,))
                    tomb=self.root/('.purge-'+key+'-'+uuid.uuid4().hex[:6])
                    if r.path.exists():
                        r.path.rename(tomb)
                        tombs.append(tomb)
            for item in summary['items']:
                key=item['id']
                self.store.runs.pop(key,None)
                self.lib.errors.pop(key,None)
                inc=self.root/'incidents'/key
                if inc.is_dir() and not inc.is_symlink():
                    shutil.rmtree(inc,ignore_errors=True)
        for tomb in tombs:
            shutil.rmtree(tomb,ignore_errors=True)
        for uid in uids:
            f=self.root/'reports'/(uid+'.html')
            if f.is_file() and not f.is_symlink():
                f.unlink(missing_ok=True)
        return f'已永久删除 {len(summary["items"])} 个采集任务'

    def delete_events(self,ids):
        uniq=list(dict.fromkeys(int(i) for i in ids))
        if not uniq:
            raise ValueError('请选择要删除的异常事件')
        uids=[]
        incidents=[]
        with self.lib.db() as db:
            marks=','.join('?' for _ in uniq)
            rows=db.execute(f'SELECT id,run,n FROM events WHERE id IN ({marks})',uniq).fetchall()
            if not rows:
                raise ValueError('未找到选中的异常事件')
            found=[r['id'] for r in rows]
            fmarks=','.join('?' for _ in found)
            if db.execute(f"SELECT 1 FROM jobs WHERE event IN ({fmarks}) AND state IN ('queued','running','retry')",found).fetchone():
                raise ValueError('选中的事件仍有正在处理的 Agent 任务，请先等待完成或取消')
            uids=[r[0] for r in db.execute(f'SELECT uid FROM reports WHERE event IN ({fmarks})',found).fetchall()]
            incidents=[(r['run'],r['n']) for r in rows]
            db.execute(f'DELETE FROM reports WHERE event IN ({fmarks})',found)
            db.execute(f'DELETE FROM jobs WHERE event IN ({fmarks})',found)
            db.execute(f'DELETE FROM reviews WHERE event IN ({fmarks})',found)
            db.execute(f'DELETE FROM evidence WHERE event IN ({fmarks})',found)
            db.execute(f'DELETE FROM events WHERE id IN ({fmarks})',found)
        for uid in uids:
            f=self.root/'reports'/(uid+'.html')
            if f.is_file() and not f.is_symlink():
                f.unlink(missing_ok=True)
        for rid,line in incidents:
            folder=self.root/'incidents'/rid
            snap=folder/(str(line)+'.json')
            if snap.is_file() and not snap.is_symlink():
                snap.unlink(missing_ok=True)
            if folder.is_dir() and not folder.is_symlink() and not any(folder.iterdir()):
                folder.rmdir()
        return f'已删除 {len(found)} 起异常事件'

    def action(self,body,upload=None):
        op=body['op']
        if op in ('restore','move') and hasattr(self,'dispatcher'):
            with self.lib.db() as db:
                if db.execute("SELECT 1 FROM jobs WHERE state IN ('queued','running','retry')").fetchone():
                    raise ValueError('请等待 Agent 完成或取消任务后再切换目录')
        if op=='settings':
            self.save(body['settings'])
            return '存储策略已保存'
        if op=='project':
            p=project(body)
            with self.lib.db() as db:
                if body.get('archive'):
                    db.execute('DELETE FROM projects WHERE name=?',(p['name'],))
                else:
                    db.execute('INSERT OR REPLACE INTO projects VALUES(?,?)',(p['name'],json.dumps(p)))
            return '已更新项目模板，历史任务保持原值'
        if op=='pin':
            run=self.store.runs[body['id']]
            with run.lock:
                run.meta['pinned']=bool(body['value'])
                run.save()
            return '保护状态已更新'
        if op=='delete_preview':
            return self.delete_preview(body.get('ids',[]))
        if op=='delete_runs':
            return self.delete_runs(body.get('ids',[]),bool(body.get('force')))
        if op=='clean_sim':
            if not self.store.dev:
                raise ValueError('当前未启用开发模式')
            sim_ids=[rid for rid,r in self.store.runs.items() if r.snapshot().get('sim') and r.snapshot()['state'] not in ACTIVE]
            if not sim_ids:
                return '没有可清理的已结束模拟任务'
            return self.delete_runs(sim_ids,True)
        if op=='delete_events':
            return self.delete_events(body.get('ids',[]))
        if op=='delete_report':
            reports.delete(self.lib,body['uid'])
            return '分析报告已删除'
        if not self.idle():
            raise ValueError('请先结束所有采集任务，再执行此操作')
        self.sync()
        old=self.root
        if op=='move':
            self.migrate(body['path'])
        elif op=='backup':
            return self.bundle()
        elif op=='export':
            return self.bundle(body['id'])
        elif op in ('restore','import'):
            self.unpack(upload or self.package(body['name']),op=='restore')
            if op=='import':
                return '任务已导入'
        elif op=='pack':
            r=self.store.runs[body['id']]
            ensure_complete(r)
            if r.meta['state']!='done':
                raise ValueError('中断任务保留原文件')
            segments.pack(r.path)
            return '分卷已压缩并逐字节校验'
        elif op=='clean':
            if not body.get('confirm') or not body['ids']:
                raise ValueError('请确认清理范围')
            self.clean(body['ids'])
            return '已清理 '+str(len(body['ids']))+' 个过期任务'
        else:
            raise ValueError('未知操作')
        return '已切换目录，原数据保留在 '+str(old)

    def scheduled(self):
        now=time.time()
        if not self.idle() or now-self.last_check<3600:
            return
        self.last_check=now
        self.auto_error=''
        p=self.policy
        if not (p['autoBackup'] or p['autoPack'] or p['autoClean']):
            return
        self.sync()
        if p['autoBackup']:
            recent=max((f.stat().st_mtime for f in self.backups.glob('ipc-backup-*.zip')),default=0)
            if now-recent>=p['backupDays']*86400:
                self.bundle()
        for row in self.details():
            if p['autoClean'] and row['eligible']:
                self.clean([row['id']])
            elif p['autoPack'] and row['canPack'] and row['age']>=p['packDays']:
                segments.pack(self.store.runs[row['id']].path)

    def worker(self):
        while not self.shutdown.is_set():
            delay=.85
            try:
                with self.lock:
                    if self.space()['critical']:
                        for r in self.store.runs.values():
                            if r.snapshot()['state'] in ACTIVE:
                                r.reason='剩余空间达到停采阈值，采集已中断'
                                r.stop_run()
                    if self.lib.sync():
                        delay=.04
                    else:
                        try:
                            self.scheduled()
                        except Exception as exc:
                            self.auto_error='自动维护失败：'+str(exc)
                    reports.archive(self.lib)
                    self.maintenance=''
            except Exception as exc:
                self.maintenance='数据维护异常：'+str(exc)
                delay=3
            self.shutdown.wait(delay)
