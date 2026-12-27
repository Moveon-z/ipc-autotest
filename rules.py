"""Versioned, run-local rules shared by collection, replay, preview and import."""
import json
import re
from functools import lru_cache

LEVELS=('P0','P1','P2')
BUILTINS=[
    ('内核崩溃','Kernel panic','P0'),('内存耗尽','Out of memory','P0'),
    ('看门狗超时','watchdog timeout','P0'),('进程崩溃','Segmentation fault','P1'),
    ('编码超时','VENC timeout','P1'),('严重错误',r'\bfatal\b','P1'),
    ('错误日志',r'\berror\b','P2')]
DEFAULT=[dict(id='base'+str(i),name=name,pattern=pat,level=level,
              mode='regex' if i>=5 else 'keyword',enabled=True,ignoreCase=True,
              project='',exclude='',window=60,threshold=1,wake=True)
         for i,(name,pat,level) in enumerate(BUILTINS)]


@lru_cache(maxsize=256)
def expression(mode,pattern,ignore_case):
    if mode=='keyword':
        pattern=re.escape(pattern)
    elif mode=='regex':
        # No groups, references, alternation or cascading repetition in capture threads.
        plain=re.sub(r'\\[\\.*+?(){}|\[\]]','',pattern)
        if re.search(r'[(){}|]|\\[0-9]',plain) or len(re.findall(r'[*+?]',plain))>1:
            raise ValueError('正则不支持分组、分支、花括号、反向引用或多个量词，请拆成多条规则')
    else:
        raise ValueError('匹配方式无效')
    try:
        rx=re.compile(pattern,re.I if ignore_case else 0)
    except re.error as exc:
        raise ValueError('正则无效：'+str(exc)) from exc
    if rx.search(''):
        raise ValueError('表达式不能匹配空字符串')
    return rx


def validate(items):
    if not isinstance(items,list) or len(items)>100:
        raise ValueError('最多允许 100 条规则')
    result=[]
    for raw in items:
        r={key:raw[key] for key in DEFAULT[0]}
        for key,limit in [('id',48),('name',48),('pattern',128),('exclude',128),('project',60)]:
            if not isinstance(r[key],str) or len(r[key])>limit or '\n' in r[key]:
                raise ValueError('规则字段无效或过长')
        if not re.fullmatch('[a-zA-Z0-9_-]+',r['id']) or not r['pattern'].strip() or not r['name'].strip():
            raise ValueError('请填写规则名和匹配内容')
        if any(v['id']==r['id'] or v['name']==r['name'] for v in result):
            raise ValueError('规则名称或编号重复')
        if r['level'] not in LEVELS or not all(type(r[k]) is bool for k in ('enabled','wake','ignoreCase')):
            raise ValueError('级别或开关无效')
        for field,maximum in [('window',86400),('threshold',1000)]:
            if type(r[field])!=int or not 1<=r[field]<=maximum:
                raise ValueError('归并窗口应为 1～86400 秒，唤醒次数为 1～1000')
        expression(r['mode'],r['pattern'],r['ignoreCase'])
        result.append(r)
    return result


class Matcher:
    def __init__(self,items,project=''):
        self.compiled=[(rule,expression(rule['mode'],rule['pattern'],rule['ignoreCase']))
                       for rule in validate(items) if rule['enabled'] and rule['project'] in ('',project)]

    def match(self,line):
        for rule,rx in self.compiled:
            if rx.search(line):
                skip=rule['exclude']
                if skip and (skip.casefold() in line.casefold() if rule['ignoreCase'] else skip in line):
                    continue
                return rule
        return None


def read(db):
    row=db.execute("SELECT value FROM options WHERE key='rules'").fetchone()
    return json.loads(row[0]) if row else dict(version=1,items=DEFAULT)


def api(lib,body):
    with lib.db() as db:
        cfg=read(db)
        op=body.get('op','list')
        if op=='preview':
            test=Matcher(body['items'],body.get('project',''))
            return [test.match(line[:8192]) for line in body['text'][:32768].splitlines()[:100]]
        if op=='save':
            if body['version']!=cfg['version']:
                raise ValueError('其他窗口已更新规则，请刷新后重试')
            cfg=dict(version=cfg['version']+1,items=validate(body['items']))
            db.execute("INSERT OR REPLACE INTO options VALUES('rules',?)",(json.dumps(cfg),))
            lib.store.rules=cfg
        return dict(**cfg,defaults=DEFAULT)
