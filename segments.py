"""Append-only segments. Offsets always refer to the uncompressed stream."""
import gzip
import re
import shutil
import time
from pathlib import Path

PART = re.compile(r'(serial|lines)(?:-\d{8})?\.(raw|jsonl)(?:\.gz)?$')


def files(folder, kind):
    stem, ext = ('serial','raw') if kind=='raw' else ('lines','jsonl')
    paths={}
    for f in folder.glob(stem+'*'):
        m=PART.fullmatch(f.name)
        if m and m[2]==ext and not f.is_symlink():
            idx=int(f.name.split('.')[0].split('-')[-1]) if '-' in f.name else 0
            if idx not in paths or f.suffix!='.gz':
                paths[idx]=f
    return [paths[k] for k in sorted(paths)]


def size(f):
    if f.suffix!='.gz':
        return f.stat().st_size
    with f.open('rb') as stream:
        stream.seek(-4,2)
        return int.from_bytes(stream.read(4),'little')


def parts(folder,kind,start=0):
    for f in files(folder,kind):
        length=size(f)
        if start>=length:
            start-=length
            continue
        with (gzip.open(f,'rb') if f.suffix=='.gz' else f.open('rb')) as stream:
            if start:
                stream.seek(start)
            yield stream
        start=0


def lines(folder,start,end):
    pos=start
    for stream in parts(folder,'lines',start):
        while pos<end:
            raw=stream.readline()
            if not raw:
                break
            pos+=len(raw)
            yield pos,raw
        if pos>=end:
            return
    if pos<end:
        raise ValueError('结构化日志缺失')


def pack(folder):
    for f in files(folder,'raw')+files(folder,'lines'):
        if f.suffix=='.gz':
            continue
        if size(f)>=2**32:
            raise ValueError('单个旧分卷超过 4 GiB，请先导出')
        dest=Path(str(f)+'.gz')
        temp=Path(str(dest)+'.tmp')
        try:
            with f.open('rb') as source,gzip.open(temp,'wb',compresslevel=5) as dst:
                shutil.copyfileobj(source,dst,1024*1024)
            with f.open('rb') as source,gzip.open(temp,'rb') as check:
                while True:
                    block=source.read(1024*1024)
                    if check.read(1024*1024)!=block:
                        raise ValueError('压缩校验失败')
                    if not block:
                        break
            temp.replace(dest)
            f.unlink()
        finally:
            temp.unlink(missing_ok=True)


class Writer:
    def __init__(self, folder, kind, limit, daily):
        self.folder,self.kind,self.limit,self.daily=folder,kind,limit,daily
        self.index=self.total=0
        self.open()

    def open(self):
        suffix=f'-{self.index:08d}' if self.index else ''
        name='serial'+suffix+'.raw' if self.kind=='raw' else 'lines'+suffix+'.jsonl'
        self.file=(self.folder/name).open('xb')
        self.day=time.strftime('%Y%m%d')
        self.index+=1

    def write(self, data):
        length=self.file.tell()
        if length and (length+len(data)>self.limit or
                       self.daily and self.day!=time.strftime('%Y%m%d')):
            self.file.close()
            self.open()
        self.file.write(data)
        self.total+=len(data)

    def flush(self):
        self.file.flush()

    def tell(self):
        return self.total

    def __enter__(self):
        return self

    def __exit__(self,*args):
        self.file.close()
