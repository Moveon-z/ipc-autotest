import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import segments
from capture import Store,Run
from vault import Vault,DEFAULT,location
from library import Library


class StorageTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name)
        self.root,self.pointer=location(self.base/'old')
        store=Store(self.root)
        self.manager=Vault(SimpleNamespace(store=store,library=Library(store)),self.pointer)
        self.m=self.manager

    def record(self,alarm=False):
        key='20260101-010101-'+('1' if alarm else '2')*10
        path=self.root/key
        path.mkdir()
        meta=dict(id=key,name='IPC',state='done',port='SIM-01',baud=115200,sim=True,
                  hardware='HW-A',firmware='1.5',project='camera',model='P1',
                  encoding='utf-8',alerts=0,lines=0,bytes=0,offset=0,started='2026-01-01T01:01:01+08:00',
                  ended='2026-01-01T02:01:01+08:00',last='2026-01-01T02:01:01+08:00',error='')
        r=Run(path,meta)
        self.m.store.runs[key]=r
        with segments.Writer(path,'raw',30,True) as raw, segments.Writer(path,'lines',320,True) as log:
            for i in range(21):
                line=('ERROR ' if alarm and i==7 else '正常')+str(i)+'\n'
                raw.write(line.encode())
                r.append(log,line)
            meta['bytes']=raw.tell()
        r.save()
        self.m.sync()
        return r

    def test_segments(self):
        r=self.record(True)
        self.assertGreater(len(segments.files(r.path,'raw')),1)
        self.assertEqual(len(r.read(0)['rows']),21)
        self.assertEqual(self.m.lib.query('logs',dict(run=r.meta['id'],term='ERROR'))['rows'][0]['n'],8)
        snap=self.root/'incidents'/r.meta['id']/'8.json'
        self.assertEqual(len(json.loads(snap.read_text(encoding='utf8'))['rows']),21)
        self.m.action(dict(op='pack',id=r.meta['id']))
        self.assertEqual(len(r.read(0)['rows']),21)
        with self.assertRaises(ValueError):
            self.m.clean([r.meta['id']])

    def test_midnight(self):
        with segments.Writer(self.root,'raw',500,True) as out:
            out.write(b'old')
            out.day='19991231'
            out.write(b'new')
        self.assertEqual(len(segments.files(self.root,'raw')),2)

    def test_backup_restore(self):
        r=self.record(True)
        self.m.action(dict(op='project',name='camera',firmware='1.5',hardware='HW-A'))
        self.m.lib.review(dict(id=1,status='已确认',author='Test',note='现场'))
        self.m.action(dict(op='pack',id=r.meta['id']))
        name=self.m.action(dict(op='backup'))
        old=self.root
        self.m.action(dict(op='restore',name=name))
        self.assertNotEqual(self.m.root,old)
        self.assertTrue((old/'workbench.db').is_file())
        self.assertEqual(self.m.projects()[0]['hardware'],'HW-A')
        self.assertEqual(self.m.lib.query('history',dict(id=1))[0]['note'],'现场')
        self.assertEqual(location(old)[0],self.m.root)
        self.assertFalse(self.m.policy['autoClean'])

    def test_import_and_cleanup(self):
        r=self.record()
        key=r.meta['id']
        name=self.m.action(dict(op='export',id=key))
        self.m.action(dict(op='pin',id=key,value=True))
        with self.assertRaises(ValueError):
            self.m.clean([key])
        self.m.action(dict(op='pin',id=key,value=False))
        self.m.action(dict(op='clean',confirm=True,ids=[key]))
        self.assertNotIn(key,self.m.store.runs)
        self.m.action(dict(op='import',name=name))
        self.assertEqual(len(self.m.store.runs[key].read(0)['rows']),21)
        with self.assertRaises(ValueError):
            self.m.action(dict(op='import',name=name))

    def test_space_and_migrate(self):
        self.record()
        self.m.save(dict(DEFAULT,segmentMB=12))
        with patch('vault.shutil.disk_usage',return_value=SimpleNamespace(total=1000,free=1)):
            self.assertTrue(self.m.space()['critical'])
        with self.assertRaises(ValueError):
            self.m.action(dict(op='move',path=str(self.root/'inner')))
        self.m.action(dict(op='move',path=str(self.base/'测试数据')))
        self.assertTrue(self.root.exists())
        self.assertEqual(self.m.policy['segmentMB'],12)

    def test_reject_foreign_file(self):
        file=self.base/'bad.zip'
        with zipfile.ZipFile(file,'w') as z:
            z.writestr('manifest.json',json.dumps(dict(format='ipc-05',scope='backup',tasks=[])))
            z.writestr('../oops.txt','bad')
        with self.assertRaises(ValueError):
            self.m.unpack(file,True)
        self.assertEqual(self.m.root,self.root)

    def test_maintenance(self):
        protected=self.record(True)
        ordinary=self.record()
        self.m.save(dict(DEFAULT,autoPack=True,autoBackup=True))
        self.m.scheduled()
        self.assertTrue(self.m.packages())
        self.assertTrue(all(t['packed'] for t in self.m.details()))
        self.m.save(dict(DEFAULT,autoClean=True))
        self.m.scheduled()
        self.assertNotIn(ordinary.meta['id'],self.m.store.runs)
        self.assertIn(protected.meta['id'],self.m.store.runs)

    def test_incident_import(self):
        r=self.record(True)
        self.m.lib.review(dict(id=1,status='已确认',author='QA',note='已复现'))
        package=self.m.package(self.m.action(dict(op='export',id=r.meta['id'])))
        new=Store(self.base/'import')
        manager=Vault(SimpleNamespace(store=new,library=Library(new)),self.base/'new.json')
        manager.action(dict(op='import'),package)
        self.assertEqual(manager.lib.query('history',dict(id=1))[0]['note'],'已复现')
        self.assertTrue((new.path/'incidents'/r.meta['id']/'8.json').exists())

    def test_policy_limits(self):
        for bad in [dict(keepDays=10),dict(reserveMB=20000),dict(segmentMB=0),dict(before=-1)]:
            with self.assertRaises(ValueError):
                self.m.save(dict(DEFAULT,**bad))

    def test_manual_delete_runs_and_events(self):
        real=self.record(True)
        real.meta['sim']=False
        real.save()
        self.m.lib.review(dict(id=1,status='已确认',author='QA',note='核实'))
        sim_run=self.record(False)
        # Non-dev mode rejects clean_sim
        with self.assertRaises(ValueError):
            self.m.action(dict(op='clean_sim'))
        # Guarded real run with alerts requires force=True
        preview=self.m.action(dict(op='delete_preview',ids=[real.meta['id']]))
        self.assertTrue(preview['guarded'])
        self.assertEqual(preview['events'],1)
        with self.assertRaises(ValueError):
            self.m.action(dict(op='delete_runs',ids=[real.meta['id']],force=False))
        # Delete single event keeps original raw log intact
        self.m.action(dict(op='delete_events',ids=[1]))
        self.assertEqual(self.m.lib.query('events',{})['rows'],[])
        self.assertFalse((self.root/'incidents'/real.meta['id']/'8.json').exists())
        self.assertTrue((real.path/'serial.raw').is_file())
        # Force delete real run removes directory & metadata
        self.m.action(dict(op='delete_runs',ids=[real.meta['id']],force=True))
        self.assertNotIn(real.meta['id'],self.m.store.runs)
        self.assertFalse(real.path.exists())
        # Dev mode allows clean_sim
        self.m.store.dev=True
        self.m.action(dict(op='clean_sim'))
        self.assertNotIn(sim_run.meta['id'],self.m.store.runs)
