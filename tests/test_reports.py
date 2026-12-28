import json
from pathlib import Path
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import dispatch
import reports
from capture import Store
from library import Library
from vault import Vault


class ReportTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)
        self.v=self.vault('source')
        self.d=self.v.dispatcher=dispatch.Dispatcher(self.v)
        self.addCleanup(self.d.close)
        self.d.api(dict(op='save',settings=dict(dispatch.DEFAULT,enabled=True,wait=0)))
        self.runid=self.v.store.start(dict(name='IPC-902',port='SIM-01',baud=115200,encoding='utf-8',
                                          firmware='FW.42',project='室内测试'))
        self.v.store.close()
        r=self.v.store.runs[self.runid]
        line='ERROR VENC timeout password=do-not-echo'
        r.meta['last']=r.meta['started']
        with (r.path/'serial.raw').open('ab') as raw,(r.path/'lines.jsonl').open('ab') as log:
            raw.write((line+'\n').encode())
            r.meta['bytes']=raw.tell()
            r.append(log,line+'\n')
            r.save()
        self.n=r.meta['lines']
        self.v.sync()

    def vault(self,name):
        store=Store(self.path/name,dev=True)
        return Vault(SimpleNamespace(store=store,library=Library(store)),self.path/(name+'.json'))

    def finish(self):
        self.d.tick()
        until=time.monotonic()+4
        while self.d.running and time.monotonic()<until:
            time.sleep(.02)
        self.assertFalse(self.d.running)

    def first(self,manager=None):
        lib=(manager or self.v).lib
        uid=reports.query(lib,{})['rows'][0]['uid']
        return reports.query(lib,dict(uid=uid))

    def annotate(self,doc):
        reports.review(self.v.lib,dict(uid=doc['uid'],revision=0,author='QA',note='等待验证',status='需修正'))

    def test_demo_snapshot_and_archive(self):
        self.finish()
        doc=self.first()
        self.assertEqual(doc['format'],'structured')
        self.assertNotIn('do-not-echo',json.dumps(doc))
        self.assertEqual(doc['analysis']['facts'][0]['lines'],[self.n])
        self.assertEqual(reports.query(self.v.lib,dict(term='fw.42'))['total'],1)
        self.assertEqual(reports.query(self.v.lib,dict(status='已采纳'))['total'],0)
        self.assertTrue(self.d.api({})['rows'][0]['report'])
        self.annotate(doc)
        with self.assertRaises(ValueError):
            self.annotate(doc)
        reports.archive(self.v.lib)
        html=(self.v.root/'reports'/(doc['uid']+'.html')).read_text(encoding='utf8')
        self.assertIn('等待验证',html)
        self.assertIn('本地模拟',html)
        self.assertFalse(self.first()['pending'])
        self.assertEqual(self.v.lib.query('events',{})['rows'][0]['status'],'待复核')
        self.assertEqual(self.first()['analysis'],doc['analysis'])

    def test_malformed_and_unsafe_output(self):
        with patch('dispatch.invoke',return_value='<script>alert(1)</script>'):
            self.finish()
        doc=self.first()
        self.assertEqual(doc['format'],'text')
        self.assertNotIn(b'<script>',reports.render(doc))
        self.assertIn(b'&lt;script&gt;',reports.render(doc))

    def test_bad_reference(self):
        answer=json.dumps(dict(summary='ok',facts=[dict(text='unknown',lines=[999])]))
        with patch('dispatch.invoke',return_value=answer):
            self.finish()
        doc=self.first()
        self.assertEqual(doc['format'],'invalid')
        self.assertFalse(doc['analysis'])
        self.assertIn('999',doc['raw'])

    def test_fence_and_sensitive_field(self):
        text='```json\n{"summary":"token=secret123","facts":[{"text":"here","lines":[7]}]}\n```'
        result=reports.scrub_response(text)
        self.assertNotIn('secret123',result)
        self.assertEqual(reports.parse(result,[{'n':7}])[0],'structured')
        self.assertEqual(reports.parse('{"summary":',[])[0],'invalid')

    def test_repeat_and_backup(self):
        self.finish()
        original=self.first()
        self.annotate(original)
        preview=self.d.api(dict(op='preview',event=1))
        self.d.api(dict(op='manual',event=1,token=preview['token']))
        self.finish()
        self.assertEqual(reports.query(self.v.lib,dict(event=1))['total'],2)
        name=self.v.action(dict(op='backup'))
        self.v.action(dict(op='restore',name=name))
        doc=reports.query(self.v.lib,dict(uid=original['uid']))
        self.assertEqual(doc['notes'][0]['author'],'QA')
        self.assertEqual(doc['rows'],original['rows'])
        self.assertEqual(reports.query(self.v.lib,{})['total'],2)
        self.assertFalse(self.d.api({})['settings']['enabled'])
        self.assertTrue(self.d.api({})['rows'][0]['report'])

    def test_single_task_transfer(self):
        self.finish()
        doc=self.first()
        self.annotate(doc)
        package=self.v.package(self.v.action(dict(op='export',id=self.runid)))
        new=self.vault('target')
        new.action(dict(op='import'),package)
        imported=self.first(new)
        self.assertEqual(imported['uid'],doc['uid'])
        self.assertIsNone(imported['job'])
        self.assertEqual(imported['status'],'需修正')
        self.assertEqual(imported['event'],new.lib.query('events',{})['rows'][0]['id'])

    def test_old_receipt_is_not_reinterpreted(self):
        with self.v.lib.db() as db:
            db.execute("UPDATE jobs SET state='done',output='旧回执'")
        for _ in range(2):
            lib=Library(self.v.store)
        self.assertEqual(reports.query(lib,{})['total'],1)
        self.assertEqual(self.first()['format'],'legacy')
        self.assertEqual(self.first()['rows'],[])

    def test_failure_and_test_job_excluded(self):
        with patch('dispatch.invoke',side_effect=TimeoutError('timeout')):
            self.finish()
        self.d.api(dict(op='test'))
        self.finish()
        self.assertEqual(reports.query(self.v.lib,{})['total'],0)

    def test_omitted_rows_render_and_transfer(self):
        r=self.v.store.runs[self.runid]
        with (r.path/'serial.raw').open('ab') as raw,(r.path/'lines.jsonl').open('ab') as log:
            for _ in range(5):
                line='ERROR VENC timeout repeat\n'
                raw.write(line.encode())
                r.append(log,line)
            r.meta['bytes']=raw.tell()
            r.save()
        self.v.sync()
        self.finish()
        doc=self.first()
        self.assertEqual(doc['format'],'structured')
        self.assertTrue(any(row.get('omitted') for row in doc['rows']))
        html=reports.render(doc).decode('utf8')
        self.assertIn('已折叠',html)
        package=self.v.package(self.v.action(dict(op='export',id=self.runid)))
        new=self.vault('target_omitted')
        new.action(dict(op='import'),package)
        imported=self.first(new)
        self.assertEqual(imported['rows'],doc['rows'])

    def test_delete_report_and_cascade(self):
        self.finish()
        reports.archive(self.v.lib)
        doc=self.first()
        html_path=self.v.root/'reports'/(doc['uid']+'.html')
        self.assertTrue(html_path.is_file())
        self.v.action(dict(op='delete_report',uid=doc['uid']))
        self.assertFalse(html_path.is_file())
        self.assertEqual(reports.query(self.v.lib,{})['total'],0)
        self.assertEqual(len(self.v.lib.query('events',{})['rows']),1)
        # Re-generate report then cascade-delete entire run
        preview=self.d.api(dict(op='preview',event=1))
        self.d.api(dict(op='manual',event=1,token=preview['token']))
        self.finish()
        reports.archive(self.v.lib)
        doc2=self.first()
        html2=self.v.root/'reports'/(doc2['uid']+'.html')
        self.assertTrue(html2.is_file())
        self.v.action(dict(op='delete_runs',ids=[self.runid],force=True))
        self.assertFalse(html2.is_file())
        self.assertEqual(reports.query(self.v.lib,{})['total'],0)
        self.assertEqual(self.v.lib.query('events',{})['rows'],[])
