import json
from pathlib import Path
import tempfile
import unittest
from capture import Store
from library import Library


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        run = self.root / 'sample'
        run.mkdir()
        self.profile = dict(name='A01',port='SIM-01',baud=115200,encoding='utf-8',model='A',firmware='1.0')
        with (run/'lines.jsonl').open('wb') as f:
            for n in range(1, 212):
                alarm=n in (1,21,61,211)
                line=f'ERROR VENC timeout frame={n}' if alarm else f'中文 line {n}'
                ts=f'2026-12-27T01:{n//60:02d}:{n%60:02d}+08:00'
                f.write((json.dumps([n,ts,line,alarm])+'\n').encode())
            meta=dict(self.profile,id='sample',state='done',offset=f.tell(),started='2026-12-27')
        (run/'meta.json').write_text(json.dumps(meta),encoding='utf8')
        self.lib=Library(Store(self.root,dev=True))
        self.lib.sync()

    def test_lookup(self):
        query=lambda **q:self.lib.query('logs',dict(run='sample',**q))
        self.assertTrue(query()['more'])
        self.assertEqual(query(offset=200)['rows'][0]['n'],201)
        self.assertEqual(len(query(term='中文 LINE 100')['rows']),1)
        self.assertEqual(len(query(alarm='1')['rows']),4)
        self.assertEqual(query(around=211)['rows'][-1]['n'],211)
        self.assertEqual(len(query(**{'from':'2026-12-27T01:03'})['rows']),32)

    def test_review_and_reindex(self):
        events=self.lib.query('events',{})['rows']
        self.assertEqual([e['hits'] for e in events],[1,1,2])
        self.assertEqual(events[0]['kind'],'编码超时')
        rid=events[0]['id']
        for status in ['误报','已确认']:
            self.lib.review(dict(id=rid,author='复核人',note='原文',status=status))
        restored=Library(Store(self.root))
        restored.sync()
        self.assertEqual(len(restored.query('events',{})['rows']),3)
        self.assertEqual(len(restored.query('events',{'status':'待复核'})['rows']),2)
        self.assertEqual(len(restored.query('history',{'id':rid})),2)

    def test_archive_keeps_evidence(self):
        self.lib.edit(dict(self.profile,editing=True,firmware='2.0'))
        self.lib.edit({'name':'A01','archived':True})
        item=self.lib.profiles()[0]
        self.assertEqual(item['archived'],1)
        self.assertEqual(item['firmware'],'2.0')
        self.assertEqual(self.lib.store.runs['sample'].meta['firmware'],'1.0')
        self.assertEqual(len(self.lib.query('events',{})['rows']),3)

    def test_profile_blocks_sim_without_dev(self):
        prod=Library(Store(self.root,dev=False))
        with self.assertRaises(ValueError):
            prod.edit(dict(self.profile,name='A02'))

    def test_event_filters(self):
        self.lib.review(dict(id=1,author='QA',status='误报',note='noise'))
        self.assertEqual(len(self.lib.query('events',dict(hideFalse='1'))['rows']),2)
        self.assertEqual(len(self.lib.query('events',dict(term='编码超时'))['rows']),3)
        self.assertEqual(len(self.lib.query('events',dict(term='不存在'))['rows']),0)
        self.assertEqual(len(self.lib.query('events',{'from':'2026-12-27','to':'2026-12-27'})['rows']),3)
        self.assertEqual(len(self.lib.query('events',{'from':'2026-12-28'})['rows']),0)
        self.assertEqual(len(self.lib.query('events',dict(source='real'))['rows']),3)
        self.assertEqual(len(self.lib.query('events',dict(source='sim'))['rows']),0)
