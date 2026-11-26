import os
import unittest
from unittest.mock import patch


@unittest.skipUnless(os.name == "nt", "需要 Windows 进程句柄")
class ClosePrivateProcessTest(unittest.TestCase):
    def setUp(self):
        from eu4_test import private_desktop

        self.native = private_desktop
        self.child = object.__new__(private_desktop.Child)
        self.child.handle = 42

    def test_reports_graceful_signal_without_terminating(self):
        with (
            patch.object(self.native, "wait", return_value=0) as wait,
            patch.object(self.native, "terminate") as terminate,
            patch.object(self.native, "close_handle") as close,
            patch.object(self.child, "poll", return_value=0),
        ):
            report = self.child.close(graceful_seconds=20)
        wait.assert_called_once_with(42, 20000)
        terminate.assert_not_called()
        close.assert_called_once_with(42)
        self.assertEqual((report["method"], report["exit_code"]), ("graceful", 0))

    def test_fallback_waits_for_actual_exit_signal(self):
        with (
            patch.object(self.native, "wait", side_effect=[258, 0]) as wait,
            patch.object(self.native, "terminate", return_value=True) as terminate,
            patch.object(self.native, "close_handle") as close,
            patch.object(self.child, "poll", return_value=1),
        ):
            report = self.child.close(graceful_seconds=20)
        self.assertEqual([call.args for call in wait.call_args_list], [(42, 20000), (42, 45000)])
        terminate.assert_called_once_with(42, 1)
        close.assert_called_once_with(42)
        self.assertEqual((report["method"], report["exit_code"]), ("terminate", 1))

    def test_timeout_is_preserved_and_handle_released(self):
        with (
            patch.object(self.native, "wait", side_effect=[258, 258]),
            patch.object(self.native, "terminate", return_value=True),
            patch.object(self.native, "close_handle") as close,
        ):
            with self.assertRaisesRegex(RuntimeError, "退出信号"):
                self.child.close()
        close.assert_called_once_with(42)
