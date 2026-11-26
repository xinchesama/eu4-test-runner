from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from eu4_test.__main__ import main
from eu4_test.storage import compact, retire_scratch, smaller_matching_save

class StorageTest(unittest.TestCase):
    def test_only_completed_identical_archives_are_linked(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            def archive(tag, status, data):
                run = root / f"20260101-000000-{tag}"
                runtime = run / "runtime"
                runtime.mkdir(parents=True)
                (run / "result.json").write_text(f'{{"status":"{status}"}}', encoding="utf-8")
                target = runtime / "sample.bin"
                target.write_bytes(data)
                os.utime(target, ns=(5_000_000_000, 5_000_000_000))
                return target

            first = archive("00000001", "passed", b"same")
            duplicate = archive("00000002", "runtime_error", b"same")
            different = archive("00000003", "passed", b"else")
            active = archive("00000004", "running", b"same")
            kept = archive("00000005", "passed", b"same")
            result = compact(root, {kept.parents[1].name}, apply=True)
            self.assertEqual(result["links_written"], 1)
            self.assertEqual(result["original_file_bytes_replaced"], 4)
            self.assertTrue(first.samefile(duplicate))
            for distinct in (different, active, kept):
                self.assertFalse(first.samefile(distinct))
            self.assertEqual(different.read_bytes(), b"else")
            self.assertEqual(duplicate.read_bytes(), b"same")

    def test_preview_preserves_independent_inodes(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            files = []
            for tag in ("cd000001", "cd000002"):
                run = root / f"20260101-000000-{tag}"
                path = run / "runtime" / "asset"
                path.parent.mkdir(parents=True)
                (run / "result.json").write_text('{"status":"passed"}', encoding="utf-8")
                files.append(path)
            files[0].write_bytes(b"same")
            shutil.copy2(*files)
            result = compact(root, set())
            self.assertEqual(result["verified_duplicate_files"], 1)
            self.assertEqual(result["links_written"], 0)
            self.assertFalse(files[0].samefile(files[1]))


    def test_completed_native_run_removes_only_scratch(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            run = root / "20260101-000000-ef123456"
            for folder in ("runtime", "profile/mod", "profile/logs", "saves"):
                output = run / folder / "sample"
                output.parent.mkdir(parents=True)
                output.write_bytes(b"sample")
            result = retire_scratch(root, run)
            self.assertEqual(result, {"removed": ["runtime", "profile/mod"], "errors": {}})
            self.assertFalse((run / "runtime").exists())
            self.assertFalse((run / "profile/mod").exists())
            self.assertTrue((run / "profile/logs/sample").is_file())
            self.assertTrue((run / "saves/sample").is_file())

    def test_run_stops_when_reusable_baseline_is_missing(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = io.StringIO()
            with patch("eu4_test.__main__.Config.resolve", return_value=SimpleNamespace(runs_dir=root)), redirect_stdout(output):
                status = main(["run", "canglong-monthly-pulse", "--json"])
            self.assertEqual(status, 2)
            self.assertIn("--reuse-runtime", json.loads(output.getvalue())["message"])
            self.assertEqual(list(root.iterdir()), [])

    def test_selects_smaller_copy_with_same_archive_members(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            original, compact, wrong = (root / name for name in ("first.eu4", "packed.eu4", "other.eu4"))
            for file, method, state in ((original, ZIP_STORED, b"x"), (compact, ZIP_DEFLATED, b"x"),
                                        (wrong, ZIP_DEFLATED, b"z")):
                with ZipFile(file, "w", compression=method) as archive:
                    archive.writestr("gamestate", state * 4096)
                    archive.writestr("meta", "country=MNG")
            self.assertEqual(smaller_matching_save(original, [wrong, compact])[0], compact)
            self.assertEqual(smaller_matching_save(original, [wrong]), (original, None))
