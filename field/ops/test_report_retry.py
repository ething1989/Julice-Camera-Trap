import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch, mock_open

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"runtime"))
import julice_report_retry as retry


class Retry(unittest.TestCase):
    def test_cadence(self):
        unit = dict(ActiveState="inactive", Result="success")
        self.assertFalse(retry.due("a", "a", 599, unit))
        self.assertTrue(retry.due("b", "a", 599, unit))
        self.assertTrue(retry.due("a", "a", 901, unit))
        unit.update(Result="exit-code")
        self.assertTrue(retry.due("a", "a", 1, unit))
        unit.update(ActiveState="activating")
        self.assertFalse(retry.due("b", "a", 1000, unit))

    def test_no_route_or_unaccepted(self):
        with patch.dict(sys.modules, fcntl=types.SimpleNamespace()), \
             patch.object(Path,"read_text",return_value="accepted"), \
             patch.object(retry.subprocess,"run") as run:
            self.assertFalse(retry.retry("pending"))
            self.assertFalse(retry.retry("accepted"))
            run.assert_not_called()

    def test_retry_only_in_client_mode(self):
        lock = types.SimpleNamespace(LOCK_SH=1, LOCK_NB=2)
        with patch.dict(sys.modules, fcntl=lock), patch("builtins.open", mock_open()), \
             patch.object(Path,"read_text",return_value="accepted"), \
             patch.object(retry,"route",return_value=True), \
             patch.object(Path,"stat",side_effect=FileNotFoundError), \
             patch.object(lock,"flock",create=True,side_effect=[BlockingIOError(),None]), \
             patch.object(retry.subprocess,"check_output",return_value="ActiveState=failed\nResult=exit-code\n"), \
             patch.object(retry.subprocess,"run") as run:
            self.assertFalse(retry.retry("accepted"))
            self.assertTrue(retry.retry("accepted"))
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][-1],str(retry.REPORTER))
            self.assertEqual(run.call_args.kwargs["timeout"],55)
