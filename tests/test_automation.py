import json
from pathlib import Path
import tempfile
import time
import threading
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import dispatch
import rules
from capture import Run, Store
from library import Library
from vault import Vault


class AutomationTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name)
        store=Store(self.base/'data',dev=True)
        self.v=Vault(SimpleNamespace(store=store,library=Library(store)),self.base/'pointer.json')
        self.d=self.v.dispatcher=dispatch.Dispatcher(self.v)
        self.addCleanup(self.d.close)
        self.custom=dict(rules.DEFAULT[0],pattern='sensor frame=',name='图像异常',id='camera',window=5)
        self.save_rules([self.custom])
        self.settings()

    def save_rules(self,items):
        return rules.api(self.v.lib,dict(op='save',items=items,version=self.v.store.rules['version']))

    def settings(self,**kwargs):
        cfg=dict(dispatch.DEFAULT,enabled=True,wait=0)
        cfg.update(kwargs)
        self.d.api(dict(op='save',settings=cfg))

    def record(self,seconds=(0,),sim=True):
        key='20261226-000000-'+format(len(self.v.store.runs),'010x')
        path=self.v.root/key
        path.mkdir()
        meta=dict(id=key,name='IPC',state='done',port='SIM-01',baud=115200,sim=sim,
                  hardware='HW-A',firmware='1.5',model='A',project='',ruleSet=self.v.store.rules,
                  encoding='utf-8',alerts=0,lines=0,bytes=0,offset=0,started='2026-12-26T00:00:00+08:00',
                  ended='2026-12-26T00:01:00+08:00',last='',error='')
        r=Run(path,meta)
        self.v.store.runs[key]=r
        with (path/'serial.raw').open('wb') as out,(path/'lines.jsonl').open('wb') as log:
            for n in seconds:
                meta['last']=f'2026-12-26T00:00:{n:02d}+08:00'
                line=f'SENSOR frame={n} password=test-secret\n'
                out.write(line.encode())
                r.append(log,line)
            meta['bytes']=out.tell()
        r.save()
        self.v.sync()
        return r

    def jobs(self):
        return self.d.api({})['rows']

    def wait(self):
        end=time.monotonic()+4
        while self.d.running and time.monotonic()<end:
            time.sleep(.02)
        self.assertFalse(self.d.running)

    def test_rule_test_scope_and_exclusion(self):
        item=dict(self.custom,pattern=r'frame=\d+',mode='regex',project='front',exclude='good')
        self.assertIsNone(rules.Matcher([item]).match('frame=2'))
        match=rules.Matcher([item],'front')
        self.assertIsNone(match.match('frame=2 good'))
        self.assertTrue(match.match('FRAME=123'))
        self.assertIsNone(match.match('frame=abc'))
        for bad in ('(a+)+','[','.*'):
            with self.assertRaises(ValueError):
                self.save_rules([dict(item,pattern=bad)])

    def test_threshold_once_and_cooldown(self):
        self.save_rules([dict(self.custom,threshold=2)])
        self.record((0,1,2,9,10))
        self.v.sync()
        self.assertEqual([j['state'] for j in self.jobs()],['skipped','queued'])
        self.d.tick()
        self.wait()
        self.assertEqual(self.jobs()[1]['state'],'done')

    def test_manual_preview_and_replay(self):
        self.settings(levels=['P2'])
        self.record()
        self.assertEqual(self.jobs(),[])
        preview=self.d.api(dict(op='preview',event=1))
        self.assertNotIn('test-secret',preview['text'])
        manual=dict(op='manual',event=1,token=preview['token'])
        self.d.api(manual)
        with self.assertRaises(ValueError):
            self.d.api(manual)
        self.d.tick()
        self.wait()
        self.assertEqual(self.jobs()[0]['state'],'done')

    def test_external_simulation_block(self):
        with patch('dispatch.executable',return_value=['codex']):
            self.settings(backend='codex')
            self.record()
            self.assertEqual(self.jobs(),[])
            self.record(sim=False)
            self.assertEqual(len(self.jobs()),1)
            self.settings(enabled=False)
            self.assertEqual(self.jobs()[0]['state'],'cancelled')

    def test_timeout_and_retry(self):
        self.settings(retries=1)
        self.record()
        with patch('dispatch.invoke',side_effect=TimeoutError('timeout')):
            self.d.tick()
            self.wait()
            self.assertEqual(self.jobs()[0]['state'],'retry')
            with self.v.lib.db() as db:
                db.execute('UPDATE jobs SET next=0')
            self.d.tick()
            self.wait()
            self.assertEqual(self.jobs()[0]['state'],'failed')

    def test_concurrency_and_cancel(self):
        self.settings(concurrency=1,cooldown=0)
        self.record((0,9))
        with patch('dispatch.invoke',side_effect=lambda c,prompt,cancel:cancel.wait(2) and 'cancelled'):
            self.d.tick()
            self.assertEqual(len(self.d.running),1)
            self.d.api(dict(op='cancel',id=1))
            self.wait()
            self.assertEqual(self.jobs()[1]['state'],'cancelled')

    def test_custom_backup(self):
        self.record()
        self.d.tick()
        self.wait()
        self.save_rules([])
        name=self.v.action(dict(op='backup'))
        self.v.action(dict(op='restore',name=name))
        self.assertFalse(self.v.store.rules['items'])
        self.assertEqual(self.v.lib.query('events',{})['rows'][0]['kind'],'图像异常')
        self.assertEqual(self.jobs()[0]['state'],'done')
        self.assertFalse(self.d.api({})['settings']['enabled'])
        self.assertEqual(len(self.jobs()),1)

    def test_false_alarm(self):
        self.record()
        self.v.lib.review(dict(id=1,status='误报',author='Tester',note=''))
        self.d.tick()
        self.assertEqual(self.jobs()[0]['state'],'skipped')

    def test_interrupted_job(self):
        self.record()
        with self.v.lib.db() as db:
            db.execute("UPDATE jobs SET state='running'")
        self.d.attach()
        self.assertEqual(self.jobs()[0]['state'],'failed')

    def test_commands(self):
        with patch('dispatch.executable',return_value=['cli']):
            for agent in ('codex','claude','dsh'):
                args=dispatch.command(dict(dispatch.DEFAULT,backend=agent))
                self.assertNotIn('test-secret',args)
                self.assertNotIn('--model',args)
                self.assertIn('read-only' if agent!='claude' else '--tools',args)

    def test_priority_and_throttle(self):
        self.save_rules([self.custom,dict(self.custom,id='second',name='第二条')])
        self.settings(cooldown=0,limit=1)
        self.record((1,10))
        self.assertEqual([r['category'] for r in self.jobs()],['图像异常','图像异常'])
        self.d.tick()
        self.wait()
        self.d.tick()
        self.assertEqual(self.jobs()[0]['state'],'skipped')

    def test_disabled_independent_capture(self):
        self.settings(enabled=False)
        r=self.record()
        self.assertEqual(r.meta['alerts'],1)
        self.assertEqual(self.jobs(),[])
        self.assertTrue(self.v.lib.query('events',{})['rows'])

    def test_compact_rows_and_project_notes(self):
        self.save_rules([dict(self.custom,pattern='ERR:',name='ERR错误',id='err',window=60)])
        self.v.action(dict(op='project',name='CAM-X',model='M1',hardware='v0.1',firmware='1.0',
                           notes='主控芯片 XYZ，BootROM 218=NOR校验失败 token=secret-abc'))
        key='20261228-120000-0000000001'
        path=self.v.root/key
        path.mkdir()
        meta=dict(id=key,name='IPC-001',state='done',port='SIM-01',baud=115200,sim=True,
                  hardware='v0.1',firmware='1.0',model='M1',project='CAM-X',ruleSet=self.v.store.rules,
                  encoding='utf-8',alerts=0,lines=0,bytes=0,offset=0,before=60,after=60,
                  started='2026-12-28T12:00:00+08:00',ended='2026-12-28T12:10:00+08:00',last='',error='')
        r=Run(path,meta)
        self.v.store.runs[key]=r
        entries=[]
        for i in range(1,11):
            entries.append((f'2026-12-28T12:02:{i:02d}+08:00',f'BOOT init step={i}\n'))
        for i in range(19):
            entries.append((f'2026-12-28T12:02:{20+i:02d}+08:00','ERR:\t218\n'))
        entries.append(('2026-12-28T12:08:02+08:00','ROM:\tUse nor flash.\n'))
        for i in range(21):
            entries.append((f'2026-12-28T12:08:{2+i:02d}+08:00','ERR:\t218\n'))
        for i in range(1,6):
            entries.append((f'2026-12-28T12:08:{30+i:02d}+08:00',f'RECOVERY step={i}\n'))
        with (path/'serial.raw').open('wb') as out,(path/'lines.jsonl').open('wb') as log:
            for ts,line in entries:
                meta['last']=ts
                out.write(line.encode())
                r.append(log,line)
            meta['bytes']=out.tell()
        r.save()
        self.v.sync()
        with self.v.lib.db() as db:
            eid=db.execute('SELECT id FROM events ORDER BY id DESC LIMIT 1').fetchone()[0]
            text=dispatch.payload(self.v.lib,db,eid,dispatch.config(db))
        self.assertIn('网络摄像头',text)
        self.assertIn('hit_line',text)
        self.assertNotIn('secret-abc',text)
        data=json.loads(text.rsplit('---DATA---\n',1)[1])
        self.assertEqual(data['hit_line'],31)
        self.assertEqual(data['hits'],21)
        self.assertNotIn('hit',data)
        self.assertIn('BootROM 218',data['project_notes'])
        self.assertLessEqual(len(data['rows']),41)
        nums={row['n'] for row in data['rows']}
        self.assertIn(1,nums)
        self.assertIn(30,nums)
        self.assertIn(31,nums)
        self.assertIn(56,nums)
        self.assertTrue(any(row.get('omitted') for row in data['rows']))
        self.d.tick()
        self.wait()
        backup=self.v.action(dict(op='backup'))
        self.v.action(dict(op='restore',name=backup))
        self.assertIn('BootROM 218',self.v.projects()[0]['notes'])

    def test_stderr_summary_redacted(self):
        import sys
        code="import sys; sys.stderr.write('auth failed token=top-secret-999\\n'); sys.exit(2)"
        with patch('dispatch.command',return_value=[sys.executable,'-I','-c',code]):
            with self.assertRaises(RuntimeError) as ctx:
                dispatch.invoke(dict(dispatch.DEFAULT,timeout=10),'prompt',threading.Event())
        msg=str(ctx.exception)
        self.assertIn('退出码 2',msg)
        self.assertIn('auth failed',msg)
        self.assertNotIn('top-secret-999',msg)

    def test_dev_mode_guards(self):
        prod_store=Store(self.base/'prod',dev=False)
        prod_vault=Vault(SimpleNamespace(store=prod_store,library=Library(prod_store)),self.base/'prod.json')
        prod_disp=prod_vault.dispatcher=dispatch.Dispatcher(prod_vault)
        self.addCleanup(prod_disp.close)
        status=prod_disp.api({})
        self.assertFalse(status['dev'])
        self.assertNotEqual(status['settings']['backend'],'demo')
        with self.assertRaises(ValueError):
            prod_disp.api(dict(op='save',settings=dict(dispatch.DEFAULT,backend='demo')))
        with self.assertRaises(ValueError):
            prod_disp.api(dict(op='detect',settings=dict(dispatch.DEFAULT,backend='demo')))

    def test_delete_and_prune_jobs(self):
        self.record()
        # Queued job cannot be deleted directly
        with self.assertRaises(ValueError):
            self.d.api(dict(op='delete',id=1))
        self.d.tick()
        self.wait()
        # Also create a test job and a skipped/cancelled job
        self.d.api(dict(op='test'))
        self.d.tick()
        self.wait()
        self.assertEqual(len(self.jobs()),2)
        pruned=self.d.api(dict(op='prune'))
        self.assertEqual(pruned['deleted'],1)
        self.assertEqual(len(self.jobs()),1)
        # Delete remaining done job preserves its generated report
        self.d.api(dict(op='delete',id=1))
        self.assertEqual(self.jobs(),[])
        with self.v.lib.db() as db:
            row=db.execute('SELECT job FROM reports').fetchone()
            self.assertIsNotNone(row)
            self.assertIsNone(row[0])
