import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from capture import Store

def wait_for(condition):
    for _ in range(150):
        if condition():
            return
        time.sleep(.02)
    raise AssertionError('capture timeout')


class CaptureTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name), dev=True)
        self.addCleanup(self.store.close)
        self.cfg = dict(name='IPC-01', port='SIM-01', baud=115200, encoding='utf-8')

    def test_isolation_and_replay(self):
        a = self.store.runs[self.store.start(self.cfg)]
        for override in [dict(name='other'),dict(port='SIM-02')]:
            with self.assertRaises(ValueError):
                self.store.start(dict(self.cfg, **override))
        b = self.store.runs[self.store.start(dict(self.cfg,name='other',port='SIM-02'))]
        wait_for(lambda:a.snapshot()['lines'] and b.snapshot()['lines'])
        a.stop_run()
        a.thread.join(2)
        self.assertEqual(b.snapshot()['state'],'running')
        self.store.close()
        reloaded = Store(self.store.path)
        for rid,run in reloaded.runs.items():
            self.assertEqual(run.meta['state'],'done')
            page=run.read(0)
            self.assertTrue(page['rows'][0][2].startswith('[SIM]'))
            self.assertEqual(run.read(page['cursor'])['rows'],[])
            self.assertEqual(run.meta['bytes'],(run.path/'serial.raw').stat().st_size)

    @unittest.skipUnless(os.name == 'posix','Unix PTY required')
    def test_serial_bytes(self):
        import pty
        import select
        master,slave=pty.openpty()
        self.addCleanup(os.close,master)
        self.addCleanup(os.close,slave)
        port=os.ttyname(slave)
        with patch('capture.ports',return_value={port:'test'}):
            r=self.store.runs[self.store.start(dict(self.cfg,port=port))]
            wait_for(lambda:r.snapshot()['state']=='running')
            chunks=[b'prefix \xe4',b'\xb8\xad\r\nERROR \xff\n',b'end']
            for chunk in chunks:
                os.write(master,chunk)
                time.sleep(.08)
            wait_for(lambda:r.snapshot()['bytes']==len(b''.join(chunks)))
            self.assertFalse(select.select([master],[],[],.05)[0])
            r.stop_run()
            r.thread.join(2)
            self.assertEqual(r.snapshot()['state'],'done')
            self.assertEqual((r.path/'serial.raw').read_bytes(),b''.join(chunks))
            self.assertEqual([row[2] for row in r.read(0)['rows']],['prefix 中','ERROR �','end'])
            self.assertEqual(r.meta['alerts'],1)

    def test_sim_blocked_without_dev(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        prod = Store(Path(temp.name))
        self.assertFalse(prod.dev)
        with self.assertRaises(ValueError):
            prod.start(self.cfg)
