import csv
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest

from .drive import sync

class Drive(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name)
        self.csv=self.base/"Julice-FIELD5-global-2026-12-26.csv"
        self.csv.write_bytes(b"period_start_utc,bird_rank_1\n2026-12-26T13:00:00+00:00,Wren\n")
        (self.base/"juara_environment_samples.csv").write_bytes(b"x\ny\n")
        self.bad=None
        self.remote=b""
    def runner(self,args,**kw):
        if args[1]=="copy":
            src=Path(args[2])
            self.assertEqual(list(src.iterdir()),[src/self.csv.name])
            if self.bad=="timeout":
                raise subprocess.TimeoutExpired(args,7)
            if self.bad=="replace":
                tmp=self.base/"next"
                tmp.write_bytes(self.csv.read_bytes()+b"next,another\n")
                os.replace(tmp,self.csv)
            self.remote=(src/self.csv.name).read_bytes()
            if self.bad=="partial": self.remote=self.remote[:-4]
            if self.bad=="wrong": self.remote=b"x"*len(self.remote)
            return SimpleNamespace(stdout=b"")
        info=dict(Path=self.csv.name,Size=len(self.remote),Hashes={"md5":hashlib.md5(self.remote).hexdigest()})
        return SimpleNamespace(stdout=json.dumps([info]*(2 if self.bad=="duplicate" else 1)))
    def test_retry(self):
        for self.bad in ("timeout","partial","wrong","duplicate"):
            with self.assertRaises((ValueError,subprocess.TimeoutExpired)):
                sync(self.base,"fake:",self.runner)
            self.assertFalse(list(self.base.glob(".julice-drive-*")))
        self.bad=None
        self.assertEqual(len(sync(self.base,"fake:",self.runner)),1)
        self.assertEqual(self.remote,self.csv.read_bytes())
    def test_replace(self):
        original=self.csv.read_bytes()
        self.bad="replace"
        sync(self.base,"fake:",self.runner)
        self.assertEqual(self.remote,original)
        self.bad=None
        sync(self.base,"fake:",self.runner)
        self.assertEqual(self.remote,self.csv.read_bytes())
    def test_partial_local(self):
        with self.csv.open("ab") as f: f.write(b"unfinished")
        with self.assertRaises(ValueError):
            sync(self.base,"fake:",self.runner)
        self.assertFalse(self.remote)

    @unittest.skipIf(os.name=="nt","Linux flock")
    def test_publish(self):
        from .publish import publish
        (self.base/"local").mkdir()
        folder=self.base/"state/environment-5min"
        folder.mkdir(parents=True)
        f=folder/"FIELD5-global-2026-12-26.csv"
        buf=io.StringIO()
        w=csv.writer(buf)
        w.writerow(["period_start_utc",*range(247)])
        w.writerow(["first",*range(247)])
        full=buf.getvalue().encode()
        f.write_bytes(full+b"partial")
        publish(self.base)
        out=self.base/"local"/self.csv.name
        self.assertEqual(out.read_bytes(),full)
        f.write_bytes(full+b"bad,row\n")
        with self.assertRaises(ValueError): publish(self.base)
        self.assertEqual(out.read_bytes(),full)
