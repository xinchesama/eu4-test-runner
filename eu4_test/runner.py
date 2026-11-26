"""苍龙首个实机用例，及其运行和档案归属。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
import time
from uuid import uuid4

from .environment import (Config, EnvironmentError, PROTECTED_FILES, prepare, protected_snapshot, sha256,
                          snapshot_diff, write_json)
from .evidence import CASE_ID, PLAYER, SCHEMA, START, date_key, evaluate, exit_code, observation_end
from .saves import SaveError, SaveObservation, read_save
from .storage import retire_scratch
from .windows import GameLock, HostError, OwnedGame, ReadOnlyHandles, desktop_status, eu4_processes, peak_working_set


GUARDED_EXIT_SECONDS = 60
UNLOCKED_OBSERVATION_SECONDS = 45


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class _Run:
    def __init__(self, directory: Path):
        self.dir = directory
        self.record = {"schema": SCHEMA, "case": CASE_ID, "run_id": directory.name,
                       "created_at": timestamp(), "captures": {}, "isolation_verified": False,
                       "status": "running"}
        self.stage("created")

    def stage(self, phase: str, **detail) -> None:
        self.record["phase"] = phase
        event = {"time": timestamp(), "phase": phase, **detail}
        with (self.dir / "run.log").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        write_json(self.dir / "result.json", self.record)

    def capture(self, path: Path, value: SaveObservation, digest: str, phase: str) -> None:
        self.record["captures"][phase] = {"file": path.relative_to(self.dir).as_posix(),
                                          "sha256": digest, "pid": self.record["pid"],
                                          "run_id": self.dir.name}
        self.stage(f"saved_{phase}", date=value.date,
                   value=str(value.counter) if value.counter is not None else None)


class _MonthSaves:
    def __init__(self, profile: Path, run: _Run):
        self.run = run
        self.directory = profile / "save games"
        self.out = run.dir / "saves"
        self.out.mkdir()
        self.stamps: dict[Path, tuple[int, int]] = {}
        self.processed: dict[Path, tuple[int, int]] = {}
        self.seen: set[str] = set()
        self.index = 0

    def poll(self):
        options = []
        for file in self.directory.glob("*autosave*.eu4"):
            if file.is_symlink() or file.resolve().parent != self.directory.resolve():
                raise SaveError("测试目录出现指向外部的自动档")
            try:
                stat = file.stat()
            except FileNotFoundError:
                continue
            stamp = (stat.st_size, stat.st_mtime_ns)
            if self.stamps.get(file) == stamp and self.processed.get(file) != stamp and stamp[0] > 0:
                options.append((file, stamp))
            self.stamps[file] = stamp
        result = []
        for file, stamp in sorted(options, key=lambda entry: entry[1][1]):
            temp = self.out / "reading.partial"
            try:
                shutil.copyfile(file, temp)
                stat = file.stat()
                if stamp != (stat.st_size, stat.st_mtime_ns) or temp.stat().st_size != stat.st_size:
                    continue
                digest = sha256(temp)
                if digest in self.seen:
                    self.processed[file] = stamp
                    continue
                value = read_save(temp)
                self.processed[file] = stamp
                self.seen.add(digest)
                self.index += 1
                finished = self.out / f"capture-{self.index:03d}.eu4"
                temp.replace(finished)
                result.append((finished, value, digest))
            except (FileNotFoundError, PermissionError):
                continue  # 游戏正在轮转或关闭本次写入句柄。
            except SaveError as err:
                self.processed[file] = stamp
                self.run.stage("advance", rejected_save=file.name, reason=str(err))
            finally:
                temp.unlink(missing_ok=True)
        return sorted(result, key=lambda item: date_key(item[1].date))


def _verify_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        raise HostError(f"EU4 已退出（退出码 {process.returncode}）")
    if set(eu4_processes()) != {process.pid}:
        raise HostError("发现其它 EU4 进程，停止本次测试")


def _exercise(config, prepared, run, game, process) -> None:
    deadline = time.monotonic() + config.startup_seconds
    run.stage("wait_menu")
    game.wait_menu(max(0.1, deadline - time.monotonic()))
    private_logs = prepared.user_dir / "logs"
    if not any((private_logs / name).is_file() for name in ("game.log", "setup.log", "error.log")):
        raise HostError("游戏未在私有 profile 写入日志，停止游戏输入")
    run.record["profile_logs"] = private_logs.relative_to(run.dir).as_posix()
    _verify_process(process)
    run.stage("enter_new_mng")
    game.enter_new_mng(max(0.1, deadline - time.monotonic()))
    game.screenshot("new-game")
    saves = _MonthSaves(prepared.user_dir, run)
    if any(saves.directory.glob("*.eu4")):
        raise HostError("开始推进前发现不属于新局的存档")
    run.stage("advance")
    game.set_speed_max()
    game.set_running(True)
    deadline = time.monotonic() + config.advance_seconds
    next_save = time.monotonic() + config.save_seconds
    before = None
    while time.monotonic() < min(deadline, next_save):
        _verify_process(process)
        for file, observed, digest in saves.poll():
            next_save = time.monotonic() + config.save_seconds
            if observed.player != PLAYER or observed.start_date != START:
                raise SaveError(f"存档身份不符：玩家 {observed.player}，开局 {observed.start_date}")
            run.record["player"] = observed.player
            run.record["start_date"] = observed.start_date
            if observed.version:
                run.record["game_version"] = observed.version
            if observed.counter is None:
                run.stage("baseline_value_missing", date=observed.date)
                continue
            if before is None:
                before = observed
                run.capture(file, observed, digest, "before")
            elif date_key(observed.date) >= observation_end(before.date):
                run.capture(file, observed, digest, "after")
                return
        time.sleep(1)
    if before is None:
        raise SaveError("观察超时，未取得带 MNG 国级计数的基线存档")
    raise SaveError("观察超时，未取得跨过完整日历月的晚期档")


def _verify_daily(config, prepared, run, make_desktop, desktop_error) -> None:
    run_dir = run.dir
    protected_paths = [config.daily_dir / name for name in PROTECTED_FILES]
    daily_before = None
    try:
        with ReadOnlyHandles(protected_paths):
            run.stage("snapshot_before")
            daily_before = protected_snapshot(config.daily_dir)
            write_json(run_dir / "protected-before.json", daily_before)
            recovery = run_dir / "protected-originals"
            recovery.mkdir()
            for path in protected_paths:
                if path.name in daily_before and path.suffix in {".txt", ".json"}:
                    shutil.copyfile(path, recovery / path.name)
                    if sha256(recovery / path.name) != daily_before[path.name]:
                        raise HostError(f"无法确认日常配置的原始备份：{path.name}")
            run.stage("launch")
            try:
                with (run_dir / "game-stdout.log").open("wb") as stdout, \
                        OwnedGame(prepared.exe, prepared.user_dir, stdout) as process:
                    run.record["pid"] = process.pid
                    run.record["launched_at"] = timestamp()
                    game = make_desktop(process, config.templates_dir, run_dir)
                    try:
                        _exercise(config, prepared, run, game, process)
                    except (OSError, desktop_error, HostError, SaveError, KeyboardInterrupt) as err:
                        run.record["failure_phase"] = run.record["phase"]
                        run.record["initial_error"] = str(err)
                        try:
                            game.screenshot("failure")
                        except (OSError, desktop_error):
                            pass
                        raise
                    finally:
                        run.record["peak_game_working_set_bytes"] = peak_working_set(int(process._handle))
            finally:
                if run.record.get("pid"):
                    run.stage("guarded_exit", previous_phase=run.record["phase"], seconds=GUARDED_EXIT_SECONDS)
                    time.sleep(GUARDED_EXIT_SECONDS)
    finally:
        if daily_before is not None:
            if run.record.get("pid"):
                run.stage("observe_after_release", seconds=UNLOCKED_OBSERVATION_SECONDS)
                time.sleep(UNLOCKED_OBSERVATION_SECONDS)
                run.record["isolation_observation"] = {
                    "guarded_exit_seconds": GUARDED_EXIT_SECONDS,
                    "unlocked_seconds": UNLOCKED_OBSERVATION_SECONDS,
                }
            run.stage("snapshot_after", previous_phase=run.record["phase"])
            daily_after = protected_snapshot(config.daily_dir)
            write_json(run_dir / "protected-after.json", daily_after)
            delta = snapshot_diff(daily_before, daily_after)
            run.record["daily_diff"] = delta
            run.record["isolation_files"] = {
                name: sha256(run_dir / name) for name in ("protected-before.json", "protected-after.json")
            }
            if any(delta.values()):
                run.record["failure_phase"] = "snapshot_after"
                raise HostError("日常目录的存档、配置或日志有变化，已停止并保存对照")
            run.record["isolation_verified"] = True


def run_case(config: Config) -> dict:
    # Pillow 与 Win32 桌面只在实机入口加载。
    from .desktop import DesktopError, GameDesktop

    config.verify_paths()
    config.runs_dir.mkdir(parents=True, exist_ok=True)
    run_dir = config.runs_dir / (datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:8])
    run_dir.mkdir()
    run = _Run(run_dir)
    try:
        with GameLock():
            desktop_status()
            if eu4_processes():
                raise HostError("检测到已经在运行的 EU4")
            run.stage("prepare")
            try:
                prepared = prepare(config, run_dir)
                run.record["environment"] = prepared.metadata
                run.record["runtime"] = prepared.exe.relative_to(run_dir).as_posix()
                _verify_daily(config, prepared, run, GameDesktop, DesktopError)
            finally:
                try:
                    if eu4_processes():
                        run.record["scratch_cleanup"] = {"deferred": "检测到仍在运行的 EU4"}
                    else:
                        run.record["scratch_cleanup"] = retire_scratch(config.runs_dir, run_dir)
                except (OSError, ValueError, HostError) as error:
                    run.record["scratch_cleanup"] = {"deferred": str(error)}
    except SaveError as err:
        run.record.update(status="evidence_missing", message=str(err))
    except (OSError, HostError, EnvironmentError, DesktopError, subprocess.SubprocessError) as err:
        run.record.update(status="runtime_error", message=str(err))
    except KeyboardInterrupt:
        run.record.update(status="runtime_error", message="用户或控制端中止实机运行")
    if run.record["status"] == "running":
        run.record = evaluate(run_dir, run.record)
    if run.record["status"] not in {"passed", "assertion_failed"}:
        run.record.setdefault("failure_phase", run.record["phase"])
    run.record.update(exit_code=exit_code(run.record), finished_at=timestamp(), result_file=str(run_dir / "result.json"))
    run.stage("finished", status=run.record["status"])
    return run.record
