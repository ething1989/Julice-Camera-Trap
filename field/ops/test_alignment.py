from datetime import datetime, timedelta, timezone
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"runtime"/"juara_station"))
from recovery import align_stream


class Alignment(unittest.TestCase):
    def setUp(self):
        self.end = datetime(2026, 12, 25, 13, 0, tzinfo=timezone.utc)
        self.audio = SimpleNamespace(process=object(), consumed=300*48000,
                                     chunks=SimpleNamespace(qsize=lambda: 8), started=self.end-timedelta(seconds=300))

    def test_synchronized(self):
        for seconds in (37, 72037):
            now = self.end+timedelta(seconds=seconds)
            t = align_stream(self.audio, self.end, now, 300, lambda _: False)
            self.assertEqual(t, now-timedelta(seconds=1))
            self.assertEqual(t, self.audio.started+timedelta(seconds=self.audio.consumed/48000))
            length = 3*round((300-t.timestamp()%300)/3)
            self.assertEqual(length, 264)
            self.assertEqual((t+timedelta(seconds=length)).timestamp()%300, 0)

    def test_no_rewind_or_replacement(self):
        started = self.audio.started
        for seconds, taken in ((-45, False), (5, False), (299, False), (1200, True), (38, True)):
            now = self.end+timedelta(seconds=seconds)
            self.assertIsNone(align_stream(self.audio, self.end, now, 300, lambda _: taken))
            self.assertEqual(self.audio.started, started)


if __name__=="__main__":
    unittest.main()
