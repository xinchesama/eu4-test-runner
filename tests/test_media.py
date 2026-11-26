import io
import os
from pathlib import Path
import subprocess
import tempfile
from time import monotonic
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from eu4_test.capture import MediaRun
from eu4_test.observation import Frame
from eu4_test.media import MIB, MediaPolicy, Mp4, encoder_path


def colored_png(color):
    with io.BytesIO() as stream:
        Image.new("RGB", (32, 24), color).save(stream, "PNG")
        return stream.getvalue()


class MediaTests(unittest.TestCase):
    def test_record_and_highlights_are_opt_in(self):
        self.assertFalse(MediaPolicy.parse({}).enabled)
        watch = MediaPolicy.parse({"watch": True})
        self.assertTrue(watch.enabled)
        self.assertFalse(watch.record or watch.ai_highlights)
        with self.assertRaises(ValueError):
            MediaPolicy.parse({"ai_highlights": "true"})

    def test_inclusive_scopes(self):
        month = MediaPolicy.parse({"record": True, "range": {
            "type": "game_date", "start": "1445.2.1", "end": "1445.2.4"}})
        self.assertTrue(month.scope.includes(1, "1445.2.4", "advance"))
        self.assertFalse(month.scope.includes(1, "1445.2.5", "advance"))
        action = MediaPolicy.parse({"ai_highlights": True, "range": {"type": "phase", "name": "ai"}})
        self.assertFalse(action.scope.includes(2, "1445.2.2", "fixed"))
        self.assertTrue(action.scope.includes(4, "1445.2.2", "ai"))
        window = MediaPolicy.parse({"record": True, "range": {"type": "seconds", "start": 2, "end": 4}})
        self.assertTrue(window.scope.includes(2, "1445.2.2", "ai"))
        self.assertFalse(window.scope.includes(4.01, "1445.2.2", "ai"))

    def test_reject_unbounded_and_invalid_ranges(self):
        for policy in ({"max_mib": 100}, {"max_seconds": True}, {"fps": 3},
                       {"range": {"type": "seconds", "start": 0, "end": float("inf")}},
                       {"range": {"type": "game_date", "start": "1445.2.4", "end": "1445.2.1"}},
                       {"range": {"type": "phase", "name": "desktop"}},
                       {"range": {"type": "phase", "name": []}}):
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                MediaPolicy.parse(policy)

    def test_encoding_is_bounded_and_decodable(self):
        try:
            ffmpeg = encoder_path()
        except (ImportError, RuntimeError):
            self.skipTest("需要可选的媒体依赖")
        with tempfile.TemporaryDirectory() as directory:
            final = Path(directory) / "sample.mp4"
            recording = Mp4(final, ffmpeg=ffmpeg, fps=1, max_seconds=3, budget=4*MIB)
            for color in ("red", "green", "blue"):
                self.assertTrue(recording.add(colored_png(color)))
            self.assertFalse(recording.can_write)
            result = recording.finish()
            self.assertEqual(result["frames_submitted"], 3)
            self.assertLessEqual(result["bytes"], 4*MIB)
            self.assertEqual(list(Path(directory).iterdir()), [final])
            decode = subprocess.run([ffmpeg, "-v", "error", "-i", str(final),
                                     "-f", "null", "-"], capture_output=True, timeout=15,
                                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            self.assertEqual(decode.returncode, 0, decode.stderr)

    def test_highlight_requires_authorization_and_excludes_out_of_scope_frames(self):
        try:
            encoder_path()
        except (ImportError, RuntimeError):
            self.skipTest("需要可选的媒体依赖")
        choice = Mock(return_value={"highlight": True, "rationale": "记录游戏事件"})
        frame_date = "1445.2.1"
        event = {"event": "sample", "date": frame_date}
        with tempfile.TemporaryDirectory() as directory, patch.object(MediaRun, "_sample"):
            root = Path(directory)
            denied = MediaRun(MediaPolicy.parse({}), None, root, decide_highlight=choice)
            denied.mark("ai")
            self.assertFalse(denied.highlight(event))
            denied.close()
            choice.assert_not_called()

            policy = MediaPolicy.parse({"ai_highlights": True, "range": {"type": "phase", "name": "ai"}})
            allowed = MediaRun(policy, None, root, decide_highlight=choice)
            allowed.mark("fixed")
            past = Frame(colored_png("red"), frame_date, "fixed", frame_date)
            allowed._accept(past, monotonic(), allowed._in_scope(0, frame_date, frame_date, past.action))
            self.assertFalse(allowed.highlight(event))
            allowed.mark("ai")
            allowed._accept(Frame(colored_png("green"), frame_date, "ai", frame_date), monotonic(), True)
            self.assertTrue(allowed.highlight(event))
            allowed._accept(Frame(colored_png("blue"), frame_date, "ai", frame_date), monotonic(), True)
            report = allowed.close()
            self.assertEqual(report["status"], "passed")
            self.assertEqual(report["artifacts"][0]["frames_submitted"], 2)
            self.assertTrue(report["highlight_decision"]["selected"])
            self.assertEqual([item.name for item in root.glob("*.mp4")], ["highlight.mp4"])
            choice.assert_called_once()
