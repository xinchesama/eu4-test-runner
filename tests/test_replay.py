from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest

from eu4_test.environment import sha256, write_json
from eu4_test.evidence import CASE_ID, START, evaluate
from eu4_test.runner import _MonthSaves, _Run


class ReplayTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run = Path(temp.name)
        (self.run / "saves").mkdir()
        isolation = {}
        for name in ("protected-before.json", "protected-after.json"):
            target = self.run / name
            write_json(target, {"settings.txt": "observed"})
            isolation[name] = sha256(target)
        self.record = {"schema": 1, "case": CASE_ID, "run_id": self.run.name, "pid": 100,
                       "isolation_verified": True, "isolation_files": isolation,
                       "start_date": START, "player": "MNG", "captures": {}}
        self.save("before", "1444.12.15", "4.000")
        self.save("after", "1445.2.1", "5.000")

    def save(self, phase, date, value, player="MNG", start_date=START, campaign="one-campaign"):
        path = self.run / "saves" / f"{phase}.eu4"
        variables = f"NE_dev_calls_auto={value}" if value is not None else ""
        path.write_text(f"EU4txt\ndate={date}\nplayer={player}\nstart_date={start_date}\ncampaign_id={campaign}\n"
                        f"countries={{MNG={{variables={{{variables}}}}}}}\n", encoding="utf-8")
        self.record["captures"][phase] = {"file": f"saves/{path.name}", "sha256": sha256(path),
                                          "run_id": self.run.name, "pid": 100}

    def test_public_cli_reads_both_artifacts_with_no_game(self):
        write_json(self.run / "result.json", self.record)
        proc = subprocess.run([sys.executable, "-m", "eu4_test", "replay", str(self.run), "--json"],
                              capture_output=True, check=False, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["assertion"]["before"]["value"], "4.000")
        self.assertEqual(data["assertion"]["after"]["date"], "1445.2.1")

    def test_same_counter_is_a_failed_assertion(self):
        self.save("after", "1445.2.1", "4.000")
        self.assertEqual(evaluate(self.run, self.record)["exit_code"], 1)

    def test_other_country_is_missing_evidence(self):
        self.save("after", "1445.2.1", "5.000", player="O00")
        self.assertEqual(evaluate(self.run, self.record)["exit_code"], 3)

    def test_first_snapshot_from_old_bookmark_is_not_evidence(self):
        self.save("before", "1444.12.15", "4.000", start_date="1444.11.12")
        self.assertEqual(evaluate(self.run, self.record)["exit_code"], 3)

    def test_different_campaign_with_matching_country_is_not_evidence(self):
        self.save("after", "1445.2.1", "5.000", campaign="different-campaign")
        self.assertEqual(evaluate(self.run, self.record)["exit_code"], 3)

    def test_one_day_short_rejects_the_observation(self):
        self.save("after", "1445.1.31", "5.000")
        self.assertEqual(evaluate(self.run, self.record)["exit_code"], 3)

    def test_missing_counter_is_not_imputed_as_zero(self):
        self.save("after", "1445.2.1", None)
        self.assertEqual(evaluate(self.run, self.record)["exit_code"], 3)

    def test_non_finite_and_fractional_counters_are_missing_evidence(self):
        for value in ("sNaN", "-2", "4.5"):
            with self.subTest(value=value):
                self.save("before", "1444.12.15", value)
                self.assertEqual(evaluate(self.run, self.record)["exit_code"], 3)

    def test_digest_mismatch_invalidates_previously_passing_report(self):
        self.assertEqual(evaluate(self.run, self.record)["exit_code"], 0)
        (self.run / "saves" / "after.eu4").write_text("changed", encoding="utf-8")
        self.assertEqual(evaluate(self.run, self.record)["exit_code"], 3)

    def test_external_artifact_path_is_rejected(self):
        self.record["captures"]["after"]["file"] = "saves/../elsewhere.eu4"
        self.assertEqual(evaluate(self.run, self.record)["exit_code"], 3)

    def test_isolation_evidence_needs_both_original_files(self):
        (self.run / "protected-after.json").unlink()
        self.assertEqual(evaluate(self.run, self.record)["exit_code"], 3)

    def test_runtime_failure_survives_replay(self):
        self.record["status"] = "runtime_error"
        self.assertEqual(evaluate(self.run, self.record)["exit_code"], 2)

    def test_corrupt_rotated_save_does_not_block_a_fresh_save(self):
        run_dir = self.run / "fresh-run"
        run_dir.mkdir()
        profile = run_dir / "profile"
        directory = profile / "save games"
        directory.mkdir(parents=True)
        older = directory / "older_autosave.eu4"
        older.write_bytes(b"EU4txt\ncountries={")
        (directory / "autosave.eu4").write_bytes((self.run / "saves" / "before.eu4").read_bytes())
        reader = _MonthSaves(profile, _Run(run_dir))
        self.assertEqual(reader.poll(), [])
        captured = reader.poll()
        self.assertEqual([value.date for _, value, _ in captured], ["1444.12.15"])
