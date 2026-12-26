from pathlib import Path
import json
import subprocess as sp
import tempfile
import unittest
from unittest.mock import patch
import update as u

class Update(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root=Path(td.name)
        p=patch.multiple(u,BASE=root,LINK=root/"live",MARK=root/"accepted",PENDING=root/"transaction")
        p.start()
        self.addCleanup(p.stop)
        self.old=root/"old"
        self.old.mkdir()
        self.new=root/"new"
        self.new.mkdir()
        self.rev="b"*40
        self.before="a"*40
        u.store(u.MARK,self.before)
        u.switch(self.old)
    def fake(self,*args,**kw):
        if args[0]=="remote":return u.ORIGIN.encode()
        if args[0]=="rev-parse":return self.rev.encode()
        return b"archive"
    def test_partial(self):
        with patch.object(u,"git",side_effect=[u.ORIGIN.encode(),sp.TimeoutExpired("fetch",30)]):
            with self.assertRaises(sp.TimeoutExpired): u.update()
        self.assertEqual(u.LINK.resolve(),self.old)
        self.assertEqual(u.MARK.read_text().strip(),self.before)
        with self.assertRaises(Exception): u.read_release(b"broken")
    def test_failed_start_and_retry(self):
        with patch.object(u,"git",side_effect=self.fake), patch.object(u,"read_release",return_value={"test.py":b"code"}), \
             patch.object(u,"stage",return_value=self.new),patch.object(u,"health",return_value=True), \
             patch.object(u,"restart",side_effect=[RuntimeError("bad probe"),None,None]):
            with self.assertRaises(RuntimeError): u.update()
            self.assertEqual(u.LINK.resolve(),self.old)
            self.assertEqual(u.MARK.read_text().strip(),self.before)
            u.update()
            self.assertEqual(u.LINK.resolve(),self.new)
            self.assertEqual(u.MARK.read_text().strip(),self.rev)
    def test_interrupted_switch(self):
        u.store(u.PENDING,json.dumps(dict(new=self.rev,previous=str(self.old),recorder=False)))
        u.switch(self.new)
        with patch.object(u,"restart") as restart:
            u.recover()
            restart.assert_called_once_with(False)
        self.assertEqual(u.LINK.resolve(),self.old)
        self.assertFalse(u.PENDING.exists())
