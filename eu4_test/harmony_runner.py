"""在 E 盘私有游戏副本上验证 Harmony 静默启动和大明自然跨月。"""
import argparse
from pathlib import Path
import json
import os
import subprocess
import threading
import time
import winreg

from .capture import MediaRun
from .media import encoder_path
from .environment import Config, PROTECTED_FILES, protected_snapshot, read_json, sha256, write_json
from .evidence import PLAYER, START, date_key, evaluate, observation_end
from .private_desktop import Child, Desktops, snapshot, windows
from .runner import _MonthSaves, _Run, timestamp
from .saves import SaveError
from .shared_runtime import baseline_dlcs, stage_harmony_profile
from .storage import is_reparse, smaller_matching_save
from .windows import GameLock, HostError, ReadOnlyHandles, eu4_processes, peak_working_set

REPO = Path(__file__).resolve().parents[1]
LOCAL = REPO / ".local" / "harmony"

CLI = Path(os.environ.get("EU4_HARMONY_CLI", LOCAL / "eu4-harmony-cli-0.3.2-windows-x64" / "eu4-harmony.exe"))

def steam_ready():
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam\ActiveProcess") as key:
        return bool(winreg.QueryValueEx(key, "ActiveUser")[0] and winreg.QueryValueEx(key, "pid")[0])

class Observation:
    def __init__(self, desktops, directory):
        self.desktops = desktops
        self.directory = directory
        self.done = threading.Event()
        self.ready = threading.Event()
        self.report = {}
        self.thread = threading.Thread(target=self.watch, daemon=True)
        self.thread.start()

    def watch(self):
        try:
            foreground, cursor, before = snapshot(self.desktops.host)
            previous = foreground, cursor, set(before)
            self.ready.set()
            new_visible = set()
            count = focuses = moves = 0
            with (self.directory / "host-observation.jsonl").open("w", encoding="utf-8") as events:
                while True:
                    f, c, active = snapshot(self.desktops.host)
                    visible = {(h, pid) for h, (pid, show) in active.items() if show and not before.get(h, (0, False))[1]}
                    focuses += f != previous[0]
                    moves += c != previous[1]
                    state = f, c, set(active)
                    if not count or state != previous:
                        events.write(json.dumps({"at": timestamp(), "foreground": f,
                                                 "cursor": c, "new_visible": sorted(visible)}) + "\n")
                        events.flush()
                    new_visible.update(visible)
                    count += 1
                    previous = state
                    if self.done.wait(0.10):
                        break
            self.report = {"samples": count, "focus_changes": focuses, "cursor_changes": moves,
                           "new_visible": sorted(new_visible)}
        except Exception as error:
            self.report = {"error": str(error)}
            self.ready.set()

    def close(self):
        self.done.set()
        self.thread.join(timeout=10)
        if self.thread.is_alive():
            raise RuntimeError("宿主观察未完成")
        return self.report

class Harmony:
    def __init__(self, run, process):
        self.run = run
        self.process = process
        self.identity = None

    def check(self):
        code = self.process.poll()
        if code is not None:
            raise RuntimeError(f"私有 EU4 进程已退出，代码 {code:#x}")

    def call(self, name, *args, timeout=15, audit=True):
        self.check()
        result = subprocess.run([str(CLI), "game", name, *args, "--compact", "--timeout", str(timeout)],
                                creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True, timeout=timeout+10)
        self.check()
        err = result.stderr.decode("utf-8", "replace").strip()
        out = result.stdout.decode("utf-8", "replace").strip()
        if audit:
            with (self.run.dir / "harmony-actions.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"at": timestamp(), "action": name, "arguments": args,
                                         "exit_code": result.returncode, "stdout": out, "stderr": err}, ensure_ascii=False) + "\n")
        if result.returncode:
            raise RuntimeError(f"{name} 返回 {result.returncode}：{err or out}")
        value = json.loads(out)
        return value.get("result", value) if isinstance(value, dict) else value

    def ready(self, timeout=230):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.check()
            try:
                menu = self.call("menu", timeout=4)
            except (RuntimeError, subprocess.TimeoutExpired):
                self.check()
            else:
                if menu["place"] == "main_menu":
                    self.identity = menu["process"]
                    return menu
            time.sleep(.75)
        raise RuntimeError("Harmony 主菜单未就绪")

    def screenshot(self, filename):
        return self.call("screenshot", "--out", str(self.run.dir / filename), timeout=25)



def resolve_questions(api, run, state, *, capture=None):
    questions = api.call("question.list")
    if not questions:
        raise RuntimeError(f"游戏报告等待事件，但无可见事件：{state}")
    for question in questions[:1]:
        pending = run.dir / "question-pending.json"
        answer = run.dir / "question-approved.json"
        write_json(pending, question)
        run.stage("event_review", event=question.get("event"), date=state["date"])
        if (question.get("event") == "jiannanshishen.2"
                and question.get("options") == [{"option": 0, "text": "jiannanshishen.2.n"}]):
            if capture:
                capture.highlight({"event": question["event"], "date": state["date"],
                                   "country": PLAYER, "title": "江南奴变",
                                   "known_effect": "苍龙江南事件脚本的唯一选项启动区域叛乱效果"})
            write_json(answer, {"question": question["id"], "option": 0,
                                "basis": "苍龙跨月夹具的已验收唯一选项"})
        deadline = time.monotonic() + 180
        while not answer.exists():
            api.check()
            if time.monotonic() >= deadline:
                raise RuntimeError("游戏内事件选项未完成核对")
            time.sleep(.4)
        approved = read_json(answer)
        options = {entry["option"] for entry in question["options"]}
        if approved.get("question") != question["id"] or approved.get("option") not in options:
            raise RuntimeError("核对的事件选择与当前游戏事件不同")
        api.call("question.answer", "--question", str(question["id"]), "--option", str(approved["option"]))
        run.stage("event_answered", event=question.get("event"), option=approved["option"],
                  basis=approved.get("basis", ""))
        answer.rename(run.dir / f"question-{question['id']}-confirmed.json")
        pending.rename(run.dir / f"question-{question['id']}-prompt.json")

def prepare_media(media, capture_core):
    if capture_core is not None:
        if not media or not media.enabled:
            raise ValueError("指定画面 core 前请先选择媒体功能")
        capture_core = capture_core.resolve(strict=True)
        if capture_core.suffix.casefold() != ".dll" or not capture_core.is_file():
            raise ValueError("指定的画面 core 必须是本机 DLL 文件")
    if media and (media.record or media.ai_highlights):
        encoder_path()
    return capture_core


def launch_private(desktops, runtime, profile, capture_core=None):
    argv = [runtime / "eu4.exe", "-harmony_hidden", f"--userdir={profile}"]
    environment = {"SDL_AUDIODRIVER": "dummy"}
    if capture_core is not None:
        argv.append(f"-harmony_core={capture_core}")
        environment["EU4_TEST_PRIVATE_PRESENT"] = "1"
        settings = profile / "eu4-harmony" / "settings.txt"
        settings.parent.mkdir(exist_ok=True)
        settings.write_text("frame_rate_limit=30\n", encoding="utf-8")
    return Child(desktops.name, argv, runtime, environment=environment)


def month_case(api, profile, run, screenshots, media):
    run.stage("enter_new_mng")
    api.call("menu.start", "--country", PLAYER, timeout=380)
    session = api.call("session.get")
    if session["player"] != PLAYER or session["date"] != START or session.get("observing"):
        raise RuntimeError(f"实际开局不是预期的 1444.11.11 大明：{session}")
    run.record.update(player=PLAYER, start_date=START)
    if screenshots:
        api.screenshot("mng-start.png")
    if any((profile / "save games").glob("*.eu4")):
        raise RuntimeError("新局开始推进前发现旧存档")
    if media and media.enabled:
        capture = MediaRun(media, api, run.dir)
        try:
            run.stage("media_ready", url=capture.overview.get("url"))
            capture.mark("advance")
            advance_months(api, profile, run, capture=capture)
        finally:
            run.record["media"] = capture.close()
    else:
        advance_months(api, profile, run)


def advance_months(api, profile, run, *, capture=None):
    saves = _MonthSaves(profile, run)
    baseline = None
    for days in (22, 31, 30, 31, 31, 19):
        run.stage("advance", days=days)
        state = api.call("time.advance", "--days", str(days), "--speed", "5", timeout=160)
        if state.get("date") is None:
            raise RuntimeError(f"推进未返回游戏日期：{state}")
        if state.get("stopped") == "question":
            resolve_questions(api, run, state, capture=capture)
        elif state.get("stopped") != "date":
            raise RuntimeError(f"推进未达到指定天数：{state}")
        limit = time.monotonic() + 35
        while time.monotonic() < limit:
            api.check()
            observed = saves.poll()
            if not observed:
                time.sleep(.5)
                continue
            for path, payload, digest in observed:
                if payload.player != PLAYER or payload.start_date != START:
                    raise SaveError("存档玩家或开局日期与夹具不一致")
                if payload.counter is None:
                    continue
                run.record["game_version"] = payload.version
                if baseline is None:
                    baseline = payload
                    run.capture(path, payload, digest, "before")
                elif date_key(payload.date) >= observation_end(baseline.date):
                    run.capture(path, payload, digest, "after")
                    if capture:
                        capture.highlight({"event": "monthly_pulse", "date": payload.date,
                                           "country": PLAYER, "counter_before": str(baseline.counter),
                                           "counter_after": str(payload.counter)})
                    return
            break
    raise SaveError("没有取得覆盖完整日历月的两份 MNG 月档")


def _owned_files(directory, folder, pattern):
    path = directory / folder
    if not path.is_dir() or path.resolve() != directory.resolve() / folder:
        return []
    return [file for file in path.glob(pattern)
            if file.is_file() and not is_reparse(file.lstat())]


def _select_month_captures(run):
    candidates = _owned_files(run.dir, "saves", "capture-*.eu4")
    originals = {}
    for phase, capture in run.record["captures"].items():
        selected = run.dir / capture["file"]
        if selected not in candidates or sha256(selected) != capture["sha256"]:
            continue
        compact, contents = smaller_matching_save(selected, candidates)
        if contents is not None:
            originals[phase] = {"archive": capture.copy(), "member_sha256": contents}
            capture.update(file=compact.relative_to(run.dir).as_posix(), sha256=sha256(compact))
    if originals:
        run.record["original_capture_wrappers"] = originals


def _discard_temporary_assets(run):
    try:
        with GameLock():
            if eu4_processes():
                run.record["retention_deferred"] = "仍检测到 EU4 进程"
                return
            candidates = _owned_files(run.dir, "profile/gfx/flags", "flagfiles_*.tga")
            if run.record.get("scenario_status") == "passed":
                candidates += _owned_files(run.dir, "saves", "capture-*.eu4")
                candidates += _owned_files(run.dir, "profile/save games", "*autosave*.eu4")
            retained = {run.dir / item["file"] for item in run.record["captures"].values()}
            reclaimed = 0
            for candidate in candidates:
                if candidate not in retained:
                    try:
                        size = candidate.stat().st_size
                        candidate.unlink()
                        reclaimed += size
                    except OSError as error:
                        run.record.setdefault("retention_errors", []).append(str(error))
            run.record["reclaimed_temporary_bytes"] = reclaimed
    except (HostError, OSError) as error:
        run.record["retention_deferred"] = str(error)



def shutdown_game(run, child, desktop):
    run.stage("shutdown_requested")
    posted = False
    request_error = None
    try:
        posted = child.request_quit(desktop)
    except (RuntimeError, OSError) as error:
        request_error = str(error)
    report = child.close(graceful_seconds=20 if posted else 0)
    report["private_quit_posted"] = posted
    if request_error:
        report["request_error"] = request_error
    run.record["shutdown"] = report
    run.stage("private_process_exited", **report)



def run_harmony(config: Config, directory: Path, source: Path, *, screenshots=False,
                media=None, capture_core=None, require_idle=False) -> dict:
    capture_core = prepare_media(media, capture_core)
    directory = directory.absolute()
    if directory.parent.resolve() != config.runs_dir or not directory.name.endswith("-harmony"):
        raise ValueError("实机必须使用独立的 Harmony 跑次目录")
    if any(config.runs_dir.is_relative_to(path) or path.is_relative_to(config.runs_dir)
           for path in config.protected_roots()):
        raise ValueError("运行目录与只读输入或日常资料重叠")
    if not CLI.is_file():
        raise FileNotFoundError("缺少本机 Harmony CLI，请安装已校验版本")
    if not steam_ready():
        raise ValueError("需要先登录并运行 Steam")
    with GameLock(), Desktops() as desktops:
        if eu4_processes():
            raise ValueError("启动前发现另一 EU4 进程")
        directory.mkdir()
        status = _Run(directory)
        runtime, profile = stage_harmony_profile(config.runs_dir, source.absolute(), directory)
        exe = runtime / "eu4.exe"
        if (runtime / "winmm.dll").exists():
            raise ValueError("纯脚本私有基准存在 winmm.dll")
        status.record.update(runtime=str(exe),
                             environment={"backend": "harmony-native-v0.3.2",
                                          "runtime_reused_from": runtime.parent.name,
                                          "exe": sha256(exe),
                                          "core_sha256": sha256(runtime / "eu4-harmony" / "eu4_harmony_core.dll"),
                                          "mods": read_json(profile / "dlc_load.json")["enabled_mods"]})
        if capture_core is not None:
            status.record["environment"]["capture_core_sha256"] = sha256(capture_core)
        before = protected_snapshot(config.daily_dir)
        write_json(directory / "protected-before.json", before)
        observer = Observation(desktops, directory)
        launched = None
        try:
            if not observer.ready.wait(5) or observer.report.get("error"):
                raise RuntimeError("无法在测试启动前建立宿主观察")
            status.stage("fault_injection")
            probe = desktops.flood_test()
            status.record["fault_injection"] = probe
            write_json(directory / "fault-injection.json", [probe])
            if probe["host_popup_seen"] or require_idle and (probe["focus_changed"] or probe["cursor_changed"]):
                raise RuntimeError("故障试验期间检测到宿主输入或窗口变化")
            with ReadOnlyHandles([config.daily_dir / name for name in PROTECTED_FILES]):
                try:
                    if not steam_ready():
                        raise RuntimeError("Steam 在启动前已退出")
                    time.sleep(.3)
                    status.stage("hidden_launch")
                    launched = launch_private(desktops, runtime, profile, capture_core)
                    status.record.update(pid=launched.pid, launched_at=timestamp())
                    api = Harmony(status, launched)
                    status.stage("wait_menu")
                    menu = api.ready(timeout=config.startup_seconds)
                    if not any(pid == launched.pid for pid, _ in windows(desktops.private).values()):
                        raise RuntimeError("无法在独立桌面核对游戏进程窗口")
                    if any(pid == launched.pid for pid, _ in windows(desktops.host).values()):
                        raise RuntimeError("在宿主桌面发现 EU4 窗口")
                    if not (profile / "logs" / "setup.log").is_file():
                        raise RuntimeError("未在私有 profile 找到 EU4 日志")
                    if screenshots:
                        api.screenshot("hidden-menu.png")
                    status.stage("hidden_menu", menu=menu)
                    month_case(api, profile, status, screenshots, media)
                finally:
                    if launched is not None:
                        try:
                            status.record["peak_game_working_set_bytes"] = peak_working_set(launched.handle)
                        finally:
                            shutdown_game(status, launched, desktops.private)
                    status.stage("observe_after_exit")
                    time.sleep(12)
            time.sleep(12)
        except SaveError as error:
            status.record.update(status="evidence_missing", message=str(error))
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
            status.record.update(status="runtime_error", message=str(error))
        finally:
            status.record["host_observation"] = observer.close()
        after = protected_snapshot(config.daily_dir)
        write_json(directory / "protected-after.json", after)
    status.record["isolation_verified"] = before == after
    status.record["isolation_files"] = {name: sha256(directory / name) for name in
                                        ("protected-before.json", "protected-after.json")}
    status.record["strict_silence"] = (
        bool(status.record["host_observation"].get("samples"))
        and not any(status.record["host_observation"].get(key) for key in
                    ("focus_changes", "cursor_changes", "new_visible", "error"))
    )
    launch_failure = status.record.get("message") if status.record["status"] == "runtime_error" else None
    if set(status.record["captures"]) == {"before", "after"}:
        _select_month_captures(status)
        status.record["status"] = "running"
    status.record = evaluate(directory, status.record)
    if status.record["status"] == "passed":
        expected_dlcs = baseline_dlcs(source)
        if expected_dlcs is not None and list(status.record.get("effective_dlcs", ())) != expected_dlcs:
            status.record.update(status="evidence_missing", exit_code=3, message="实际 DLC 清单缺少已验收的基准或与其不同")
    status.record["scenario_status"] = status.record["status"]
    status.record["scenario_message"] = status.record.get("message")
    host = status.record["host_observation"]
    owned = status.record["pid"] if "pid" in status.record else None
    status.record["owned_host_windows"] = [item for item in host.get("new_visible", []) if item[1] == owned]
    if (host.get("error") or not host.get("samples") or status.record["owned_host_windows"]
            or require_idle and not status.record["strict_silence"]):
        status.record.update(status="runtime_error", exit_code=2, message="宿主观察没有达到静默采样条件")
    if status.record["status"] == "passed" and media and media.enabled:
        if status.record.get("media", {}).get("status") != "passed":
            status.record.update(status="evidence_missing", exit_code=3, message="可选媒体画面验收未通过")
    if launch_failure:
        status.record.update(status="runtime_error", exit_code=2, message=launch_failure)
    status.record.update(finished_at=timestamp(), result_file=str(directory / "result.json"))
    status.stage("archive_verified")
    _discard_temporary_assets(status)
    status.stage("finished")
    return status.record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--reuse-runtime", type=Path, required=True)
    parser.add_argument("--screenshots", action="store_true")
    args = parser.parse_args()
    result = run_harmony(Config.resolve(None, {}), args.run, args.reuse_runtime, screenshots=args.screenshots)
    print(json.dumps(result, ensure_ascii=False))
    return result["exit_code"]
