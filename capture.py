"""Receive-only IPC capture. Each run owns a source and a directory."""
import codecs
import segments
import rules
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
import uuid
from datetime import datetime

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'wheels' / 'pyserial-3.5-py2.py3-none-any.whl'))
import serial
from serial.tools import list_ports

BAUDS = [9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600, 1500000]
SIM = ['SIM-01', 'SIM-02', 'SIM-03', 'SIM-04']
ACTIVE = ('starting', 'running', 'stopping')
ALERT = re.compile(r'kernel panic|out of memory|segmentation fault|watchdog timeout|VENC timeout|\b(?:error|fatal)\b', re.I)


def ports():
    return {p.device: p.description or p.device for p in list_ports.comports()}


def stamp():
    return datetime.now().astimezone().isoformat(timespec='milliseconds')


def simulate(index):
    messages = [
        'SYS heartbeat uptime={}s status=ok', 'ISP exposure=8ms gain=1.4',
        'VENC h264 1920x1080 fps=25 bitrate=2048kbps', 'RTSP clients=1 stream=main',
        'SD recording segment={} free=19842MB', 'WiFi RSSI=-53dBm link=up']
    msg = 'ERROR VENC timeout frame={}' if index % 20 == 7 else messages[index % len(messages)]
    return ('[SIM] ' + msg.format(index) + '\r\n').encode()


class Run:
    def __init__(self, path, meta):
        self.path, self.meta = path, meta
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.thread = None
        self.pending = ''
        self.space_check=None
        self.matcher=rules.Matcher(meta.get("ruleSet",{}).get("items",rules.DEFAULT),meta.get("project",""))
        self.decoder = codecs.getincrementaldecoder(meta['encoding'])(errors='replace')

    def save(self):
        with self.lock:
            temp = self.path / 'meta.tmp'
            temp.write_text(json.dumps(self.meta, ensure_ascii=False), encoding='utf8')
            temp.replace(self.path / 'meta.json')

    def snapshot(self):
        with self.lock:
            return dict(self.meta)

    def append(self, log, text, final=False):
        # Keep split multibyte characters and incomplete lines across reads.
        parts = (self.pending + text).split('\n')
        self.pending = parts.pop()
        while len(self.pending) >= 8192:
            parts.append(self.pending[:8192])
            self.pending = self.pending[8192:]
        if final and self.pending:
            parts.append(self.pending)
            self.pending = ''
        if not parts:
            return
        with self.lock:
            m = self.meta
            for part in parts:
                line = part.rstrip('\r')
                alarm = bool(self.matcher.match(line))
                record = [m['lines'] + 1, m['last'], line, alarm]
                log.write((json.dumps(record, ensure_ascii=False) + '\n').encode())
                m['lines'] += 1
                m['alerts'] += int(alarm)
            log.flush()
            m['offset'] = log.tell()

    def collect(self):
        m = self.meta
        source = None
        status, error = 'done', ''
        try:
            opts=(m['segmentMB']*1024**2,m['daily'])
            with segments.Writer(self.path,'raw',*opts) as raw, segments.Writer(self.path,'lines',*opts) as log:
                if not m['sim']:
                    source = serial.Serial(port=None, baudrate=m['baud'], timeout=0.25,
                                           exclusive=True if os.name == 'posix' else None)
                    source.dtr = source.rts = False
                    source.port = m['port']
                    source.open()
                with self.lock:
                    if not self.stop.is_set():
                        m['state'] = 'running'
                    self.save()
                last_save, index = time.monotonic(), 0
                try:
                    while not self.stop.is_set():
                        if source:
                            chunk = source.read(min(32768, max(1, source.in_waiting)))
                        else:
                            chunk = simulate(index)
                            index += 1
                        if chunk:
                            raw.write(chunk)
                            raw.flush()
                            with self.lock:
                                m['bytes'] += len(chunk)
                                m['last'] = stamp()
                            self.append(log, self.decoder.decode(chunk))
                        if time.monotonic() - last_save > 3:
                            if self.space_check and self.space_check():
                                raise ValueError('剩余空间达到停采阈值，采集已中断')
                            self.save()
                            last_save = time.monotonic()
                        if not source:
                            self.stop.wait(1)
                finally:
                    self.append(log, self.decoder.decode(b'', final=True), True)
        except Exception as exc:
            status, error = 'failed', str(exc)
        finally:
            try:
                if source:
                    source.close()
            finally:
                with self.lock:
                    if getattr(self,'reason',None):
                        status,error='failed',self.reason
                    m.update(state=status, error=error, ended=stamp())
                    self.save()

    def stop_run(self):
        with self.lock:
            if self.meta['state'] in ACTIVE:
                self.meta['state'] = 'stopping'
                self.stop.set()

    def read(self, cursor):
        # A byte cursor only advances across complete JSON lines.
        end = self.snapshot()['offset']
        if not end:
            return dict(rows=[], cursor=0, skipped=False)
        if cursor < 0 or cursor > end:
            raise ValueError('日志位置无效，请刷新')
        skipped=end-cursor>131072
        iterator=segments.lines(self.path,max(end-131072,cursor),end)
        if skipped:
            next(iterator,None)
        rows=[json.loads(raw) for _,raw in iterator]
        return dict(rows=rows[-500:], cursor=end, skipped=skipped or len(rows)>500)


class Store:
    def __init__(self, directory, dev=False):
        self.path = directory
        self.dev = bool(dev)
        self.policy = {}
        self.rules = dict(version=1,items=rules.DEFAULT)
        directory.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.runs = {}
        self.warnings = []
        for path in sorted(directory.glob('*/meta.json'), reverse=True):
            try:
                m = json.loads(path.read_text(encoding='utf8'))
                if path.parent.name!=m['id'] or path.parent.is_symlink():
                    raise ValueError('任务目录与编号不一致')
                r = Run(path.parent, m)
                if m['state'] in ACTIVE:
                    m.update(state='failed', ended=stamp(), error='后台意外退出，记录可能不完整，请核对设备后重新建任务。')
                    m['bytes'] = sum(segments.size(f) for f in segments.files(r.path,'raw'))
                    end=sum(segments.size(f) for f in segments.files(r.path,'lines'))
                    for pos,raw in segments.lines(r.path,m['offset'],end):
                        if not raw.endswith(b'\n'):
                            break
                        n,ts,_,alarm=json.loads(raw)
                        m.update(lines=n,last=ts,offset=pos,alerts=m['alerts']+int(alarm))
                    r.save()
                self.runs[m['id']] = r
            except Exception as exc:
                self.warnings.append(f'{path.parent.name} 记录读取失败：{exc}')

    def start(self, body):
        name, port = body['name'].strip(), body['port']
        baud, enc = int(body['baud']), body['encoding']
        if not re.fullmatch(r'[\w. -]{1,40}', name):
            raise ValueError('设备编号请使用中英文、数字、空格、点、横线或下划线')
        if baud not in BAUDS or enc not in ('utf-8', 'gb18030'):
            raise ValueError('串口参数不支持')
        if port in SIM and not self.dev:
            raise ValueError('当前未启用开发模式，不支持模拟串口')
        if port not in SIM and port not in ports():
            raise ValueError('未找到该串口，请重新检测')
        with self.lock:
            for r in self.runs.values():
                m = r.snapshot()
                if m['state'] in ACTIVE and (port == m['port'] or name.casefold() == m['name'].casefold()):
                    raise ValueError('该设备或端口正在采集，请先结束原任务')
            rid = datetime.now().strftime('%Y%m%d-%H%M%S-') + uuid.uuid4().hex[:10]
            meta = dict(ruleSet=self.rules,project=str(body.get('project',''))[:60], hardware=str(body.get('hardware',''))[:60],
                        segmentMB=self.policy.get('segmentMB',64),daily=self.policy.get('daily',True),
                        before=self.policy.get('before',50),after=self.policy.get('after',50),id=rid, name=name, port=port, sim=port in SIM, baud=baud, encoding=enc,
                        model=str(body.get('model', ''))[:60], firmware=str(body.get('firmware',''))[:60],
                        started=stamp(), state='starting', ended='', last='', error='',
                        lines=0, bytes=0, alerts=0, offset=0)
            r = Run(self.path / rid, meta)
            r.space_check=getattr(self,"space_check",None)
            r.path.mkdir()
            r.save()
            self.runs[rid] = r
            r.thread = threading.Thread(target=r.collect, daemon=True)
            r.thread.start()
            return rid

    def close(self):
        for r in list(self.runs.values()):
            r.stop_run()
            if r.thread:
                r.thread.join(3)
