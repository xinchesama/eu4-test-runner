import random
import unittest
from unittest.mock import Mock

from eu4_test.desktop import DesktopError, GameDesktop, Match, match_template


class TemplateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from PIL import Image
            import numpy  # noqa: F401
        except ImportError as exc:
            raise unittest.SkipTest(f"需要离线图像依赖：{exc}") from exc
        cls.image = Image

    def setUp(self):
        randomizer = random.Random(461)
        self.pattern = self.image.frombytes("L", (20, 15), randomizer.randbytes(20 * 15))
        self.frame = self.image.new("L", (200, 120), 130)

    def test_locates_button_with_client_offset(self):
        self.frame.paste(self.pattern, (44, 39))
        result = match_template(self.frame, self.pattern, (16, 10, 144, 110))
        self.assertEqual(result.center, (54, 46))
        self.assertGreater(result.score, 0.99)
        self.assertGreater(result.margin, 0.025)

    def test_equal_matches_have_no_separation(self):
        self.frame.paste(self.pattern, (44, 39))
        self.frame.paste(self.pattern, (100, 69))
        result = match_template(self.frame, self.pattern, (16, 10, 144, 110))
        self.assertAlmostEqual(result.score, 1)
        self.assertAlmostEqual(result.margin, 0)

    def test_solid_region_does_not_manufacture_signal(self):
        result = match_template(self.frame, self.pattern, (16, 10, 144, 110))
        self.assertEqual(result.score, 0)


class DesktopGuardTests(unittest.TestCase):
    def setUp(self):
        self.driver = GameDesktop.__new__(GameDesktop)
        self.driver.last_frame = None
        self.driver.u = Mock()
        self.driver.click = Mock()
        self.driver._failure = Mock()
        self.driver._capture = Mock(return_value=object())
        self.driver._foreground = Mock()
        self.match = Match((1575, 25), (1550, 0), 1, 0.2)

    def test_window_focus_loss_refuses_native_input(self):
        self.driver._foreground.side_effect = DesktopError("focus lost")
        for key in ("escape", "f6", "f10"):
            with self.assertRaisesRegex(DesktopError, "focus lost"):
                self.driver.key(key)
        self.driver.u.SendInput.assert_not_called()

    def test_mixed_pause_matches_refuse_to_toggle(self):
        self.driver._match = Mock(return_value=self.match)
        with self.assertRaisesRegex(DesktopError, "无法唯一识别"):
            self.driver.set_running(False)
        self.driver.click.assert_not_called()
        self.driver._failure.assert_called_once_with("failed_pause_state")

    def test_correct_pause_state_is_idempotent(self):
        self.driver._match = Mock(side_effect=lambda _frame, state: None if state == "running" else self.match)
        self.driver.set_running(False)
        self.driver.click.assert_not_called()

    def test_missing_console_calibration_refuses_all_input(self):
        self.driver.templates = {}
        self.driver.key = Mock()
        self.driver.type_text = Mock()
        with self.assertRaisesRegex(DesktopError, "没有已标定的控制台模板"):
            self.driver.save_console("baseline_01")
        self.driver.key.assert_not_called()
        self.driver.type_text.assert_not_called()
