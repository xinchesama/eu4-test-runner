from dataclasses import replace
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from eu4_test.environment import Config, EFFECT, EnvironmentError, HOOK, PreparedRun, protected_snapshot, snapshot_diff
from eu4_test.runner import _Run, _verify_daily
from eu4_test.windows import HostError, ReadOnlyHandles
from eu4_test.desktop import REQUIRED_TEMPLATES


class EnvironmentTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.config = Config(root / "game", root / "daily", root / "sync.ps1", root / "assets",
                             root / "history", root / "gameplay", root / "runs", root / "templates")
        for path in (*self.config.protected_roots(), self.config.templates_dir):
            path.mkdir()
        for file in (self.config.game_dir / "eu4.exe", self.config.daily_dir / "settings.txt",
                     self.config.sync_script, self.config.gameplay_dir / HOOK,
                     self.config.gameplay_dir / EFFECT,
                     *(self.config.templates_dir / name for name in REQUIRED_TEMPLATES)):
            file.parent.mkdir(parents=True, exist_ok=True)
            file.touch()

    def test_portable_harmony_config_needs_no_mod_authoring_tree(self):
        from unittest.mock import patch
        from eu4_test.environment import write_json
        directory = self.config.runs_dir.parent
        path = directory / "portable.json"
        with patch("eu4_test.environment.REGISTRY", directory / "missing-registry.json"):
            write_json(path, {"game_dir": str(self.config.game_dir), "daily_dir": str(self.config.daily_dir),
                              "runs_dir": str(self.config.runs_dir)})
            config = Config.resolve(path, {})
        self.assertIsNone(config.sync_script)
        self.assertEqual(config.protected_roots(), (config.game_dir, config.daily_dir))

    def test_run_output_may_not_overlap_a_read_only_input(self):
        self.config.verify_paths()
        with self.assertRaises(EnvironmentError):
            replace(self.config, runs_dir=self.config.daily_dir / "output").verify_paths()

    def test_protected_snapshot_observes_same_size_saved_content_changes(self):
        saved = self.config.daily_dir / "save games" / "test.eu4"
        saved.parent.mkdir()
        saved.write_bytes(b"old")
        before = protected_snapshot(self.config.daily_dir)
        saved.write_bytes(b"new")
        after = protected_snapshot(self.config.daily_dir)
        self.assertEqual(snapshot_diff(before, after),
                         {"added": [], "removed": [], "changed": ["save games/test.eu4"]})

    def test_timeout_overflow_is_a_configuration_error(self):
        with self.assertRaises(EnvironmentError):
            Config.resolve(None, {"startup_seconds": 10**400})

    @unittest.skipUnless(os.name == "nt", "Windows 文件共享语义")
    def test_daily_file_handle_blocks_a_second_process_and_releases_cleanly(self):
        target = self.config.daily_dir / "settings.txt"
        target.write_bytes(b"protected")
        code = "import sys; from pathlib import Path; Path(sys.argv[1]).write_bytes(b'overwritten')"
        command = [sys.executable, "-c", code, str(target)]
        with ReadOnlyHandles([target]):
            attempt = subprocess.run(command, capture_output=True, check=False)
            self.assertNotEqual(attempt.returncode, 0)
            self.assertEqual(target.read_bytes(), b"protected")
        subprocess.run(command, capture_output=True, check=True)
        self.assertEqual(target.read_bytes(), b"overwritten")

    @unittest.skipUnless(os.name == "nt", "Windows 文件共享语义")
    def test_delayed_write_after_handle_release_invalidates_isolation(self):
        root = self.config.runs_dir / "isolated-run"
        root.mkdir(parents=True)
        run = _Run(root)
        prepared = PreparedRun(root / "eu4.exe", root / "profile", {})
        target = self.config.daily_dir / "settings.txt"
        target.write_bytes(b"original")

        def wait(seconds):
            if seconds == 45:
                target.write_bytes(b"late edit")

        with patch("eu4_test.runner.OwnedGame") as game, patch("eu4_test.runner._exercise"), \
                patch("eu4_test.runner.time.sleep", side_effect=wait):
            game.return_value.__enter__.return_value.pid = 501
            with self.assertRaises(HostError):
                _verify_daily(self.config, prepared, run, lambda *_: object(), RuntimeError)
        self.assertFalse(run.record["isolation_verified"])
        self.assertEqual(run.record["daily_diff"]["changed"], ["settings.txt"])
