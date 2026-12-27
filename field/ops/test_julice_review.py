import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"runtime"))
import julice_review as rev


class Review(unittest.TestCase):
    def test_selection(self):
        windows=[[("a",.85)], [("a",.25),("b",.13)], [("c",.99)]]
        self.assertEqual(rev.select(windows,[0,0,.3]),[0,1])
        self.assertEqual(rev.select(windows,[]),[])
        self.assertEqual(rev.select([None,[],[("d",.09)]],[0]*3),[])
        self.assertEqual(rev.select(windows,[.5]*3),[])
        raw=b"AA"*144000+b"BB"*144000+b"CC"*144000
        data=rev.pack(io.BytesIO(raw),SimpleNamespace(offset=0),"20261227T161500Z",windows,[0,0,.3])
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertEqual(set(z.namelist()),{"0.wav","3.wav","review.json"})
            self.assertEqual(z.read("3.wav")[44:],raw[288000:576000])

    def test_destination(self):
        with patch.object(Path,"read_text",return_value='JUARA_GDRIVE_DIR="Field Data"\nJUARA_GDRIVE_REMOTE="drive"'):
            self.assertEqual(rev.target(),"drive:Field Data/Julice encrypted review")

    def test_verification(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d)
            p=folder/"J5-20261227T161500Z.cms"
            p.write_bytes(b"complete")
            (folder/"raw.wav").write_bytes(b"never copy")
            entry=dict(Path=p.name,Size=8,Hashes={"md5":hashlib.md5(p.read_bytes()).hexdigest()})
            def runner(cmd,**kwargs):
                self.assertLessEqual(kwargs["timeout"],42)
                if cmd[1]=="copy":
                    self.assertEqual([a.name for a in Path(cmd[2]).iterdir()],[p.name])
                    return SimpleNamespace(stdout=b"")
                return SimpleNamespace(stdout=json.dumps(rows))
            for rows in ([],[dict(entry,Size=4)],[dict(entry,Hashes={})],[entry,entry]):
                rev.sync(folder,"test:data",runner)
                self.assertTrue(p.exists())
            rows=[entry]
            rev.sync(folder,"test:data",runner)
            self.assertFalse(p.exists())
            self.assertTrue(p.with_suffix(".ok").exists())
