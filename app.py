"""Local IPC workbench. Run with python3 app.py."""
import argparse
import os
import tempfile
import zipfile
import vault
import dispatch
import reports
import rules
import segments
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from urllib.parse import urlsplit, parse_qs
import webbrowser
from library import Library
from capture import ROOT, SIM, BAUDS, Store, ports


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_data(self, data, mime='application/json', status=200):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', mime + '; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Security-Policy', "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(data)

    def handle_api(self):
        manager=self.server.manager
        store = self.server.store
        lib = self.server.library
        host = '127.0.0.1:%d' % self.server.server_port
        if self.headers.get('Host') != host or self.headers.get('Origin', 'http://' + host) != 'http://' + host:
            return self.send_error(403)
        url = urlsplit(self.path)
        q = parse_qs(url.query)
        if self.command == 'POST':
            if url.path in ('/upload/import','/upload/restore') and self.headers.get('X-IPC')=='1':
                length=int(self.headers['Content-Length'])
                if length<=0 or length>manager.space()['free']-manager.policy['reserveMB']*vault.MB:
                    raise ValueError('上传文件为空或空间不足')
                with tempfile.TemporaryFile(dir=manager.root) as upload:
                    while length:
                        part=self.rfile.read(min(length,vault.MB))
                        if not part:
                            raise ValueError('文件传输中断')
                        upload.write(part)
                        length-=len(part)
                    result=manager.action(dict(op=url.path.split('/')[-1]),upload)
                return self.send_data(dict(message=result))
            if self.headers.get('Content-Type') != 'application/json' or self.headers.get('X-IPC') != '1':
                return self.send_error(403)
            size = int(self.headers['Content-Length'])
            if not 0 < size <= 1048576:
                return self.send_error(413)
            body = json.loads(self.rfile.read(size))
            if url.path=='/report-review':
                reports.review(lib,body)
                return self.send_data({'ok':True})
            if url.path=='/rules':
                return self.send_data(rules.api(lib,body))
            if url.path=='/agent':
                return self.send_data(manager.dispatcher.api(body))
            if url.path=='/manage':
                result=manager.action(body)
                return self.send_data(result if isinstance(result,dict) else dict(message=result))
            if url.path == '/start':
                if manager.space()['critical']:
                    raise ValueError('空间不足，无法开始采集')
                rid = store.start(body)
                try:
                    with lib.db() as db:
                        lib.remember(db,store.runs[rid].meta)
                except sqlite3.Error as exc:
                    store.warnings.append(f'{rid} 已启动，设备档案保存失败：{exc}')
                return self.send_data({'id':rid})
            if url.path in ('/profile','/review'):
                (lib.edit if url.path=='/profile' else lib.review)(body)
                return self.send_data({'ok':True})
            if url.path == '/stop':
                store.runs[body['id']].stop_run()
                return self.send_data({'ok': True})
            return self.send_error(404)
        if url.path=='/rules':
            return self.send_data(rules.api(lib,{}))
        if url.path=='/agent':
            return self.send_data(manager.dispatcher.api({}))
        if url.path=='/reports':
            doc=reports.query(lib,{k:v[0] for k,v in q.items()})
            ext=q.get('download',[''])[0]
            if ext in ('html','json') and 'uid' in doc:
                data=reports.render(doc) if ext=='html' else json.dumps(doc,ensure_ascii=False,indent=2).encode()
                self.send_response(200)
                self.send_header('Content-Type','application/octet-stream')
                self.send_header('Content-Disposition','attachment; filename="'+reports.title(doc)+'.'+ext+'"')
                self.send_header('Cache-Control','no-store')
                self.send_header('Content-Length',str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            return self.send_data(doc)
        if url.path=='/space':
            return self.send_data(manager.space())
        if url.path=='/storage':
            return self.send_data(manager.info())
        if url.path=='/projects':
            return self.send_data(manager.projects())
        if url.path=='/folders':
            folder=Path(q.get('path',[str(store.path.parent)])[0]).expanduser()
            if not folder.is_absolute() or str(folder).startswith(('//',chr(92)*2)):
                raise ValueError('仅支持本机目录')
            folder=folder.resolve()
            roots=[str(Path.home()),str(store.path.parent)]
            if os.name=='nt':
                roots.extend(c+':/' for c in 'CDEFGHIJKLMNOPQRSTUVWXYZ' if Path(c+':/').is_dir())
            else:
                roots.extend(['/Volumes','/'])
            return self.send_data(dict(path=str(folder),parent=str(folder.parent),roots=list(dict.fromkeys(roots)),
                children=sorted(x.name for x in folder.iterdir() if not x.name.startswith('.') and x.is_dir() and not x.is_symlink())))
        if url.path in ('/package','/evidence'):
            if url.path=='/package':
                f=manager.package(q['name'][0])
            else:
                run=store.runs[q['run'][0]]
                f=store.path/'incidents'/run.meta['id']/(str(int(q['n'][0]))+'.json')
            with f.open('rb') as src:
                self.send_response(200)
                self.send_header('Content-Type','application/octet-stream')
                self.send_header('Content-Disposition','attachment; filename="'+f.name+'"')
                self.send_header('Content-Length',str(f.stat().st_size))
                self.end_headers()
                vault.shutil.copyfileobj(src,self.wfile,vault.MB)
            return
        if url.path == '/profiles':
            return self.send_data(lib.profiles())
        if url.path in ('/events','/logs','/history'):
            return self.send_data(lib.query(url.path[1:], {k:v[0] for k,v in q.items()}))
        if url.path == '/runs':
            with store.lock:
                rows = [r.snapshot() for r in store.runs.values()]
                for row in rows:
                    row['ruleVersion']=row.pop('ruleSet',{}).get('version',0)
            return self.send_data(dict(runs=sorted(rows, key=lambda r:r['started'], reverse=True),
                                       warnings=manager.warnings()+([manager.dispatcher.error] if manager.dispatcher.error else [])+store.warnings+[f"索引异常 {k} {v}" for k,v in lib.errors.copy().items()], folder=str(store.path), dev=store.dev))
        if url.path == '/ports':
            return self.send_data(dict(sim=SIM if store.dev else [], ports=ports(), baud=BAUDS, dev=store.dev))
        if url.path == '/lines':
            return self.send_data(store.runs[q['id'][0]].read(int(q['cursor'][0])))
        if url.path == '/raw':
            r = store.runs[q['id'][0]]
            size=r.snapshot()['bytes']
            self.send_response(200)
            self.send_header('Content-Type','application/octet-stream')
            self.send_header('Content-Disposition', f'attachment; filename="{r.path.name}.raw"')
            self.send_header('Content-Length', str(size))
            self.send_header('Cache-Control','no-store')
            self.end_headers()
            for stream in segments.parts(r.path,'raw'):
                while size:
                    buf=stream.read(min(size,65536))
                    if not buf:
                        break
                    self.wfile.write(buf)
                    size-=len(buf)
            return
        files = {'/reports.js':('reports.js','application/javascript'),'/automation.js':('automation.js','application/javascript'),'/storage.js':('storage.js','application/javascript'),'/pages.js':('pages.js','application/javascript'), '/':('index.html','text/html'), '/ui.js':('ui.js','application/javascript'),
                 '/style.css':('style.css','text/css')}
        if url.path in files:
            name, mime = files[url.path]
            return self.send_data((ROOT / 'static' / name).read_bytes(), mime)
        self.send_error(404)

    def do_GET(self):
        try:
            if urlsplit(self.path).path in ('/runs','/lines','/','/ui.js','/pages.js','/storage.js','/style.css'):
                self.handle_api()
            else:
                with self.server.manager.lock:
                    self.handle_api()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (ValueError, KeyError, TypeError, AttributeError, sqlite3.Error, OSError,RuntimeError,zipfile.BadZipFile,EOFError,OverflowError) as exc:
            self.send_data({'error': str(exc)}, status=400)

    do_POST = do_GET


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--data', type=Path, default=None)
    parser.add_argument('--no-browser', action='store_true')
    parser.add_argument('--dev', action='store_true', help='启用开发模式（含模拟采集、模拟串口与本地模拟 Agent）')
    args = parser.parse_args()
    url = f'http://127.0.0.1:{args.port}/'
    try:
        server = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    except OSError as exc:
        print('本机服务启动失败，请检查端口占用及权限', url, exc)
        raise
    folder,pointer=vault.location(args.data)
    server.store = Store(folder, dev=args.dev)
    server.library = Library(server.store)
    server.manager=vault.Vault(server,pointer)
    agent=server.manager.dispatcher=dispatch.Dispatcher(server.manager)
    scheduler=threading.Thread(target=agent.loop,daemon=True)
    scheduler.start()
    worker = threading.Thread(target=server.manager.worker,daemon=True)
    worker.start()
    mode=' [开发模式]' if args.dev else ''
    print('IPC 测试工作台'+mode, url, '关闭浏览器不影响采集。请保留此窗口，Ctrl+C 退出。', flush=True)
    if not args.no_browser:
        threading.Timer(0.4, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        agent.close()
        server.store.close()
        server.manager.shutdown.set()
        worker.join()


if __name__ == '__main__':
    main()
