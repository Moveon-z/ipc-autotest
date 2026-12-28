"""Immutable event analyses with traceable evidence and separate human review."""
import html
import json
import re
import uuid
from datetime import datetime

from capture import stamp

CONTRACT = """
请只返回一个 JSON 对象，不加解释或代码围栏，格式如下。所有说明使用中文。
{"summary":"现象概述","impact":"影响或未知","facts":[{"text":"可由原文支持的事实","lines":[8]}],"hypotheses":[{"text":"待验证的原因","basis":"依据及不确定性"}],"missing":["缺失信息"],"actions":["下一步只读排查建议"]}
说明：
1. 本任务分析的是 IPC（网络摄像头）设备串口日志。输入 JSON 中 hit_line 为本次事件首次触发的行号（非次数），hits 为已归并命中次数；若某行带 omitted 字段，表示与上一保留行之间折叠了若干条内容相同的连续重复行；若提供 project_notes，可作为该项目平台与错误码参考（仍需与日志原文核对）。
2. facts 仅列出能直接由输入 rows 原文支持的事实，每条 fact 的 lines 必须至少引用 1 个 rows 中真实存在的行号，不可留空数组，不要把无行号的元数据单独写入 facts。示例中的 8 不可直接套用；若完全没有可引用行号的事实，整个 facts 留空数组 []。不要编造版本、复现条件或故障原因。"""
STATES = ('待复核','已采纳','需修正')
KINDS = {'structured':'结构化','text':'文本回执','invalid':'待核对','legacy':'历史回执'}
AGENTS = {'codex':'Codex','claude':'Claude Code','dsh':'DeepSeek Harness','demo':'本地模拟'}
DDL = """
CREATE TABLE IF NOT EXISTS reports(
 uid TEXT PRIMARY KEY, job INTEGER UNIQUE, event INTEGER NOT NULL, created REAL NOT NULL,
 backend TEXT NOT NULL, level TEXT NOT NULL, device TEXT NOT NULL, kind TEXT NOT NULL,
 summary TEXT NOT NULL, format TEXT NOT NULL, document TEXT NOT NULL,
 status TEXT DEFAULT '待复核', notes TEXT DEFAULT '[]', pending INTEGER DEFAULT 1);
CREATE INDEX IF NOT EXISTS report_order ON reports(created DESC);
CREATE INDEX IF NOT EXISTS report_event ON reports(event);
"""


def clean(text):
    from dispatch import redact
    return redact(text).encode('utf8','replace').decode('utf8')


def decode(raw):
    text=raw.strip()
    fence=re.fullmatch(r'```(?:json)?\s*(.*?)\s*```',text,re.S|re.I)
    return json.loads(fence[1] if fence else text)


def scrub_response(raw):
    """Mask individual strings before re-encoding so a token never eats JSON syntax."""
    def scrub(value):
        if isinstance(value,str):
            return clean(value)
        if isinstance(value,dict):
            return {clean(k):('[已隐藏]' if re.search(r'password|token|secret|api[_-]?key|authorization',k,re.I) else scrub(v))
                    for k,v in value.items()}
        if isinstance(value,list):
            return [scrub(v) for v in value]
        return value
    try:
        data=decode(raw)
        if isinstance(data,dict):
            return json.dumps(scrub(data),ensure_ascii=False,allow_nan=False)
    except (ValueError,RecursionError):
        pass
    return clean(raw)


def parse(raw,rows,legacy=False):
    if legacy:
        return 'legacy',{},'旧版任务未保存实际提交片段，不能核验引用。'
    try:
        obj=decode(raw)
    except (ValueError,RecursionError):
        if raw.lstrip().startswith(('{','[','```json')):
            return 'invalid',{},'返回的 JSON 不完整或无法解析，请查看原始回执。'
        return 'text',{},'Agent 返回了普通文本，请直接核对回执。'
    def text(s):
        if not isinstance(s,str) or not s.strip():
            raise ValueError
        return s.strip()
    def items(key):
        value=obj.get(key,[])
        if not isinstance(value,list) or len(value)>100:
            raise ValueError
        return value
    try:
        if not isinstance(obj,dict):
            raise ValueError
        report=dict(summary=text(obj['summary']),impact=text(obj.get('impact','未知')),facts=[],
                    hypotheses=[],missing=[text(i) for i in items('missing')],actions=[text(i) for i in items('actions')])
        allowed={r['n'] for r in rows}
        for fact in items('facts'):
            nums=fact['lines']
            if not isinstance(nums,list) or not nums or any(type(n)!=int or n not in allowed for n in nums):
                return 'invalid',{},'事实引用了缺失或未提交的行号，已保留回执，请人工核对。'
            report['facts'].append(dict(text=text(fact['text']),lines=sorted(set(nums))))
        for h in items('hypotheses'):
            report['hypotheses'].append(dict(text=text(h['text']),basis=text(h['basis'])))
        if not report['facts']:
            return 'invalid',{},'没有附带有效行号的事实，请人工核对。'
        return 'structured',report,''
    except (ValueError,TypeError,KeyError):
        return 'invalid',{},'结构化字段不符合约定，请人工核对原始回执。'


def insert(db,job,event,doc,notes=None):
    notes=notes or []
    status=notes[-1]['status'] if notes else STATES[0]
    db.execute("""INSERT INTO reports(uid,job,event,created,backend,level,device,kind,summary,format,document,status,notes)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",(doc['uid'],job,event,doc['created'],doc['backend'],doc['level'],
        doc['device'],doc['kind'],doc['analysis'].get('summary',doc['kind']),doc['format'],
        json.dumps(doc,ensure_ascii=False),status,json.dumps(notes,ensure_ascii=False)))


def receive(lib,db,jid,prompt=None):
    j=db.execute("""SELECT j.*,e.run,e.n,e.first,e.last,e.hits,e.revision FROM jobs j
        JOIN events e ON e.id=j.event WHERE j.id=? AND j.state='done'""",(jid,)).fetchone()
    if not j or not j['output'].strip() or db.execute('SELECT 1 FROM reports WHERE job=?',(jid,)).fetchone():
        return
    m=lib.store.runs[j['run']].snapshot()
    rows=json.loads(prompt.rsplit('---DATA---\n',1)[1])['rows'] if prompt else []
    raw=scrub_response(j['output'])
    fmt,analysis,warning=parse(raw,rows,not prompt)
    doc=dict(uid=uuid.uuid4().hex,version=1,created=j['finished'] or j['created'],backend=j['backend'],
             source=j['source'],device=j['device'],level=j['level'],kind=j['category'],run=j['run'],
             first=j['first'],last=j['last'],hits=j['hits'],line=j['n'],revision=j['revision'],
             info={k:m.get(k,'') for k in ('project','model','hardware','firmware','port','sim','started')},
             format=fmt,analysis=analysis,warning=warning,rows=rows,raw=raw)
    insert(db,jid,j['event'],doc)


def migrate(lib,db):
    # Connection tests, interrupted requests and empty replies are not incident reports.
    for row in db.execute("""SELECT id FROM jobs WHERE event IS NOT NULL AND state='done' AND output!=''
                           AND NOT EXISTS (SELECT 1 FROM reports WHERE job=jobs.id)""").fetchall():
        receive(lib,db,row[0])
    for row in db.execute('SELECT uid FROM reports WHERE pending=0').fetchall():
        if not (lib.store.path/'reports'/(row[0]+'.html')).is_file():
            db.execute('UPDATE reports SET pending=1 WHERE uid=?',(row[0],))


def detail(db,uid):
    row=db.execute('SELECT * FROM reports WHERE uid=?',(uid,)).fetchone()
    if not row:
        raise ValueError('未找到这份报告')
    return dict(json.loads(row['document']),notes=json.loads(row['notes']),status=row['status'],
                job=row['job'],event=row['event'],pending=bool(row['pending']))


def query(lib,q):
    with lib.db() as db:
        if q.get('uid'):
            return detail(db,q['uid'])
        where,args=[],[]
        for k in ('level','status','backend','format','event'):
            if q.get(k):
                where.append(k+'=?')
                args.append(q[k])
        if q.get('term'):
            where.append("instr(lower(device||' '||kind||' '||summary||' '||uid||' '||document),lower(?))>0")
            args.append(q['term'][:100])
        for k,op in [('from','>='),('to','<=')]:
            if q.get(k):
                where.append("date(created,'unixepoch','localtime') "+op+" ?")
                args.append(q[k])
        clause=' WHERE '+' AND '.join(where) if where else ''
        counts=dict(db.execute('SELECT status,count(*) FROM reports'+clause+' GROUP BY status',args))
        offset=max(0,int(q.get('offset',0)))
        rows=db.execute('''SELECT uid,event,job,created,backend,level,device,kind,summary,format,status,pending
            FROM reports'''+clause+' ORDER BY created DESC,uid DESC LIMIT 25 OFFSET ?',(*args,offset))
        return dict(rows=[dict(r) for r in rows],counts=counts,total=sum(counts.values()))


def review(lib,body):
    author=body['author'].strip()
    status=body['status']
    note=body['note'].strip()
    if not 1<=len(author)<=40 or status not in STATES or len(note)>2000 or (status=='需修正' and not note):
        raise ValueError('请填写复核人，标记需修正时请写明原因')
    with lib.db() as db:
        doc=detail(db,body['uid'])
        if len(doc['notes'])!=body['revision']:
            raise ValueError('复核历史已更新，请重新打开报告')
        doc['notes'].append(dict(author=author,status=status,note=note,at=stamp()))
        db.execute('UPDATE reports SET notes=?,status=?,pending=1 WHERE uid=?',
                   (json.dumps(doc['notes'],ensure_ascii=False),status,doc['uid']))


def delete(lib,uid):
    if not isinstance(uid,str) or not re.fullmatch('[a-f0-9]{32}',uid):
        raise ValueError('报告编号无效')
    with lib.db() as db:
        if not db.execute('DELETE FROM reports WHERE uid=?',(uid,)).rowcount:
            raise ValueError('未找到这份报告')
    html_file=lib.store.path/'reports'/(uid+'.html')
    if html_file.is_file() and not html_file.is_symlink():
        html_file.unlink(missing_ok=True)


def title(doc):
    return 'IPC-'+doc['uid'][:12].upper()


def render(doc):
    def esc(s):
        return html.escape(str(s))
    a=doc['analysis']
    fields=[('报告编号',title(doc)),('生成时间',datetime.fromtimestamp(doc['created']).strftime('%Y-%m-%d %H:%M:%S')),
            ('复核状态',doc['status']),('回执类型',KINDS[doc['format']]),('分析来源',AGENTS.get(doc['backend'],doc['backend'])),
            ('规则版本',doc['revision'] or '历史规则'),('串口',doc['info']['port']),
            ('设备',doc['device']),('项目',doc['info']['project']),('型号',doc['info']['model']),
            ('硬件版本',doc['info']['hardware']),('固件版本',doc['info']['firmware']),('采集任务',doc['run']),
            ('事件首次命中',doc['first']),('生成时最后命中',doc['last']),('生成时命中次数',doc['hits']),('首条行号',doc['line'])]
    heading=esc(doc['level']+' · '+doc['kind'])
    body=['<!doctype html><html lang="zh-CN"><meta charset="utf-8">',
          '<meta name="viewport" content="width=device-width,initial-scale=1">',
          '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">',
          '<title>'+esc(title(doc))+'</title><style>body{color:#17324a;max-width:900px;margin:32px auto;padding:0 24px;font:15px/1.65 system-ui;overflow-wrap:anywhere}h2{color:#00766b;font-size:18px;border-bottom:1px solid #cbdadc;padding-top:12px}dl{display:grid;grid-template-columns:9em 1fr}dt{color:#516b7e}dd{margin:0}pre{padding:12px;background:#f1f5f9;white-space:pre-wrap;overflow-wrap:anywhere}li{margin-bottom:8px}a{color:#006c64}.omitted{color:#516b7e;font-size:13px;font-style:italic;margin:4px 0}</style>',
          '<h1>'+heading+'</h1>']
    if doc['backend']=='demo':
        body.append('<b>本地模拟报告，仅用于验证流程，未调用模型。</b>')
    if doc['info']['sim']:
        body.append('<p>采集来源为模拟串口。</p>')
    body.append('<dl>'+''.join('<dt>'+k+'</dt><dd>'+esc(v or '—')+'</dd>' for k,v in fields)+'</dl>')
    if a:
        body.extend(['<h2>现象与影响</h2><p>'+esc(a['summary'])+'</p><p>'+esc(a['impact'])+'</p>',
                     '<h2>事实与引用</h2><p>行号已核对，结论仍需人工复核。</p>'])
        for f in a['facts']:
            refs=' '.join(f'<a href="#l{n}">#{n}</a>' for n in f['lines'])
            body.append('<p>'+esc(f['text'])+' '+refs+'</p>')
        for k,label in [('hypotheses','原因假设'),('missing','缺失信息'),('actions','建议排查')]:
            entries=[h['text']+' · '+h['basis'] for h in a[k]] if k=='hypotheses' else a[k]
            body.append('<h2>'+label+'</h2><ol>'+''.join('<li>'+esc(s)+'</li>' for s in entries)+'</ol>')
    else:
        body.append('<h2>需要核对</h2><p>'+esc(doc['warning'])+'</p>')
    body.append('<h2>提交时的日志片段</h2>')
    for r in doc['rows']:
        if r.get('omitted'):
            body.append('<p class="omitted">… 已折叠 %d 条内容相同的重复行 …</p>'%(r['omitted'],))
        body.append('<pre id="l%d">#%d  %s  %s</pre>'%(r['n'],r['n'],esc(r['ts']),esc(r['line'])))
    body.append('<h2>人工复核记录</h2>')
    for r in doc['notes']:
        body.append('<p>'+esc(' · '.join([r['at'],r['author'],r['status'],r['note']]))+'</p>')
    body.append('<details><summary>查看脱敏回执</summary><pre>'+esc(doc['raw'])+'</pre></details></html>')
    return '\n'.join(body).encode('utf8')


def archive(lib):
    """Retry local HTML materialization independently of the atomic SQLite receipt."""
    with lib.db() as db:
        for uid, in db.execute('SELECT uid FROM reports WHERE pending=1 LIMIT 16').fetchall():
            doc=detail(db,uid)
            folder=lib.store.path/'reports'
            folder.mkdir(exist_ok=True)
            if folder.is_symlink() or not re.fullmatch('[a-f0-9]{32}',uid):
                raise ValueError('归档路径无效')
            temp=folder/(uid+'.tmp')
            if temp.is_symlink():
                raise ValueError('归档临时文件不可为链接')
            with temp.open('wb') as file:
                file.write(render(doc))
            temp.replace(folder/(uid+'.html'))
            db.execute('UPDATE reports SET pending=0 WHERE uid=?',(uid,))


def export_records(db,z,rid):
    with z.open('reports.jsonl','w',force_zip64=True) as stream:
        for row in db.execute("""SELECT r.document,r.job,r.notes FROM reports r JOIN events e ON e.id=r.event
                              WHERE ? IS NULL OR e.run=?""",(rid,rid)):
            stream.write((json.dumps(dict(row),ensure_ascii=False)+'\n').encode())


def import_records(db,z,jobmap):
    if 'reports.jsonl' not in z.namelist():
        return
    with z.open('reports.jsonl') as stream:
        for raw in stream:
            record=json.loads(raw)
            doc=json.loads(record['document'])
            notes=json.loads(record['notes'])
            event=db.execute('SELECT id FROM events WHERE run=? AND n=?',(doc['run'],doc['line'])).fetchone()
            if not event or not re.fullmatch('[a-f0-9]{32}',doc['uid']) or doc['version']!=1:
                raise ValueError('报告与事件无法对应')
            rows=doc['rows']
            if not isinstance(rows,list) or len(rows)>41 or any(type(r['n'])!=int or not isinstance(r['line'],str) or ('omitted' in r and (type(r['omitted'])!=int or r['omitted']<1)) for r in rows):
                raise ValueError('报告证据格式错误')
            if any(n['status'] not in STATES for n in notes):
                raise ValueError('报告复核状态无效')
            doc['format'],doc['analysis'],doc['warning']=parse(doc['raw'],rows,doc['format']=='legacy')
            render(dict(doc,status=STATES[0],notes=notes))
            insert(db,jobmap.get(record['job']),event[0],doc,notes)
