"""可选固定策略和 CodeBuddy 代玩的私有实机入口。"""
import argparse
from datetime import date, datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import time
from zipfile import BadZipFile, ZipFile

from .capture import MediaRun
from .media import MediaPolicy
from .environment import Config, PROTECTED_FILES, protected_snapshot, read_json, sha256, write_json
from .harmony_runner import (Harmony, Observation, _discard_temporary_assets, launch_private,
                             prepare_media, resolve_questions, shutdown_game, steam_ready)
from .private_desktop import Desktops, windows
from .runner import _Run, timestamp
from .shared_runtime import stage_harmony_profile
from .strategy import MODEL, decide
from .windows import GameLock, ReadOnlyHandles, eu4_processes, peak_working_set
from .workshop_actions import BUILDING, PLAYER, _ducats, execute_workshop

CANDIDATES = (1816, 1821, 1822, 684)


def fixed_proposal(eligible):
    """从按固定优先级排序的候选省份中，选取优先级最高的一个。"""
    if not eligible:
        raise ValueError("eligible 不能为空列表")
    return {
        "province": eligible[0],
        "rationale": "按固定优先级排序，取首位省份",
    }


def ai_proposal(facts):
    return decide("在 EU4 大明的可建候选省份里选择一省建工坊。只返回 province 正整数和 "
                  "rationale 简短中文说明的 JSON 对象。可考虑生产、贸易品和成本。", facts)


def read_state(api):
    session, tick = api.call("session.get"), api.call("time.get")
    country = api.call("country.get", "--country", PLAYER)
    if session["player"] != PLAYER or session.get("observing") or not tick["paused"]:
        raise RuntimeError("需要已暂停的大明单人会话")
    return {"date": session["date"], "treasury": country["treasury"], "technology": country["technology"]}


def load_fixture(api, fixture):
    api.call("menu.load", "--save", fixture.stem, timeout=380)
    api.call("time.pause")
    return read_state(api)


def candidates(api):
    offered = []
    for ident in CANDIDATES:
        args = ("--province", str(ident))
        province = api.call("province.get", *args)
        options = api.call("building.options", *args)
        if province.get("owner") != PLAYER or options.get("constructing") is not None:
            continue
        choice = next((item for item in options["options"] if item["building"] == BUILDING
                       and item["action"] == "build" and item["can"] is True), None)
        if choice is not None and (cost := _ducats(choice)) is not None:
            offered.append({"province": ident, "name": province.get("name"), "cost": str(cost),
                            "trade_good": province.get("trade_good"), "development": province.get("development")})
    return offered


def new_save(folder, dest, before, stable, min_delay):
    for item in folder.glob("*.eu4"):
        info = item.stat()
        if before.get(item) == info.st_mtime_ns or not info.st_size:
            continue
        stamp = info.st_mtime_ns, info.st_size
        observed, since = stable.get(item, (None, time.monotonic()))
        if observed != stamp:
            stable[item] = stamp, time.monotonic()
            continue
        try:
            with ZipFile(item) as archive:
                gamestate = archive.getinfo("gamestate")
                compact = gamestate.compress_size < gamestate.file_size // 2
        except (OSError, BadZipFile, KeyError):
            continue
        if time.monotonic() - since >= (1.2 if compact else min_delay):
            if item != dest:
                item.rename(dest)
            return {"file": dest.name, "sha256": sha256(dest), "bytes": dest.stat().st_size}
    return None


def wait_save(api, folder, dest, before, duration):
    deadline = time.monotonic() + duration
    stable = {}
    while time.monotonic() < deadline:
        api.check()
        if result := new_save(folder, dest, before, stable, 10):
            return result
        time.sleep(.3)
    return None


def next_autosave(api, status, folder, target):
    before = {item: item.stat().st_mtime_ns for item in folder.glob("*.eu4")}
    initial = date(*map(int, api.call("time.get")["date"].split(".")))
    target_date = date(initial.year + (initial.month == 12), 1 if initial.month == 12 else initial.month+1, 1)
    current = initial
    for _ in range(8):
        steps = (target_date-current).days
        if steps <= 0:
            break
        outcome = api.call("time.advance", "--days", str(steps), "--speed", "5", timeout=160)
        current = date(*map(int, outcome["date"].split(".")))
        if outcome["stopped"] == "question":
            resolve_questions(api, status, outcome)
        elif outcome["stopped"] == "date":
            break
        else:
            raise RuntimeError("推进下月未正常结束")
    if current != target_date:
        raise RuntimeError("未准确到达对照月份的第一天")
    saved = wait_save(api,folder,target,before,65)
    if saved is not None:
        return saved
    raise RuntimeError("对照月份未得到新的真实月档")


def run_cases(api, status, folder, before, *, modes, capture=None):
    for mode in modes:
        if capture:
            capture.mark("loading")
        status.stage("load_"+mode)
        state = load_fixture(api, before)
        common = status.record.setdefault("initial_state",state)
        if state != common or sha256(before) != status.record["baseline"]["sha256"]:
            raise RuntimeError("复载后的工坊共同起点有差异")
        if common["technology"]["adm"] < 6:
            raise RuntimeError("已保存起点未达到工坊所需行政科技")
        target = folder / f"{mode}-after.eu4"
        if mode == "control":
            status.stage("save_control")
            status.record[mode] = {"save":next_autosave(api,status,folder,target)}
            continue
        if capture:
            capture.mark(mode)
        options = candidates(api)
        allowed = [item["province"] for item in options if Decimal(item["cost"]) <= Decimal(str(common["treasury"]))]
        if mode == "fixed":
            proposal = fixed_proposal(allowed)
        else:
            status.stage("model_proposal", eligible=allowed, provider="CodeBuddy", model=os.environ.get("EU4_CODEBUDDY_MODEL", MODEL))
            proposal = ai_proposal({**common, "options": [item for item in options if item["province"] in allowed]})
        status.stage("build_"+mode, proposal=proposal)
        receipt = execute_workshop(api, proposal, allowed)
        write_json(status.dir / f"{mode}-receipt.json", receipt)
        if receipt["status"] != "passed":
            raise RuntimeError(f"{mode} 工坊回执失败：" + (receipt.get("reason") or receipt["status"]))
        if capture:
            capture.highlight({"event": "workshop_started", "date": state["date"],
                               "mode": mode, "province": proposal["province"], "cost": receipt["cost"]})
        status.stage("save_"+mode)
        status.record[mode] = {"receipt": f"{mode}-receipt.json", "save":next_autosave(api,status,folder,target),
                               "province": proposal["province"], "cost": receipt["cost"]}
    status.stage("workshop_actions_recorded")



def main(argv=None):
    parser = argparse.ArgumentParser(description="在私有苍龙大明存档运行工坊试验")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--reuse-runtime", type=Path, required=True)
    parser.add_argument("--seed-save", type=Path, required=True)
    parser.add_argument("--mode", choices=("fixed", "ai", "pair"), default="fixed")
    parser.add_argument("--media-config", type=Path)
    parser.add_argument("--capture-core", type=Path)
    options = parser.parse_args(argv)
    media = MediaPolicy.parse(read_json(options.media_config)) if options.media_config else None
    capture_core = prepare_media(media, options.capture_core)
    config = Config.resolve(options.config, {})
    base = options.reuse_runtime.resolve(strict=True)
    seed = options.seed_save.resolve(strict=True)
    if (not steam_ready() or base.parent != config.runs_dir
            or seed.suffix.casefold() != ".eu4" or not seed.is_relative_to(config.runs_dir)
            or any(config.runs_dir.is_relative_to(item) or item.is_relative_to(config.runs_dir)
                   for item in config.protected_roots())):
        raise ValueError("请检查已登录的 Steam、私有基准和同卷私有存档")
    digest = sha256(seed)
    modes = ("fixed", "ai", "control") if options.mode == "pair" else (options.mode,)
    run = config.runs_dir / (datetime.now().strftime("%Y%m%d-%H%M%S") + "-harmony")
    with GameLock(), Desktops() as desktops:
        if eu4_processes():
            raise RuntimeError("已有 EU4 进程")
        run.mkdir()
        status = _Run(run)
        status.record.update(case="workshop-fixed-ai" if options.mode == "pair" else "workshop",
                             mode=options.mode, runtime_reused_from=base.name)
        runtime, profile = stage_harmony_profile(config.runs_dir, base, run)
        fixture = profile / "save games/workshop-baseline.eu4"
        os.link(seed, fixture)
        status.record["baseline"] = {"file": fixture.name, "sha256": digest, "source": str(seed),
                                     "bytes": fixture.stat().st_size}
        before = protected_snapshot(config.daily_dir)
        write_json(run / "protected-before.json", before)
        observer = Observation(desktops, run)
        child = None
        try:
            with ReadOnlyHandles([config.daily_dir / name for name in PROTECTED_FILES]):
                try:
                    if not observer.ready.wait(5) or observer.report.get("error"):
                        raise RuntimeError("宿主观察未就绪")
                    status.stage("hidden_launch")
                    child = launch_private(desktops, runtime, profile, capture_core)
                    status.record["pid"] = child.pid
                    api = Harmony(status, child)
                    status.stage("wait_menu")
                    api.ready(timeout=config.startup_seconds)
                    if (not any(pid == child.pid for pid, _ in windows(desktops.private).values())
                            or any(pid == child.pid for pid, _ in windows(desktops.host).values())):
                        raise RuntimeError("无法确认私有桌面的窗口归属")
                    if media and media.enabled:
                        capture = MediaRun(media, api, run)
                        try:
                            status.stage("media_ready", url=capture.overview.get("url"))
                            run_cases(api, status, fixture.parent, fixture, modes=modes, capture=capture)
                        finally:
                            status.record["media"] = capture.close()
                    else:
                        run_cases(api, status, fixture.parent, fixture, modes=modes)
                finally:
                    if child:
                        status.record["peak_game_working_set_bytes"] = peak_working_set(child.handle)
                        shutdown_game(status, child, desktops.private)
            status.record["status"] = "passed"
            if media and media.enabled and status.record["media"]["status"] != "passed":
                status.record.update(status="evidence_missing", message="可选媒体画面验收未通过")
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
            status.record.update(status="runtime_error", message=str(error))
        finally:
            status.record["host_observation"] = observer.close()
        after = protected_snapshot(config.daily_dir)
        write_json(run / "protected-after.json", after)
        visible = status.record["host_observation"].get("new_visible", [])
        status.record["isolation_verified"] = (before == after and sha256(seed) == digest
                                                and not any(pid == status.record.get("pid") for _, pid in visible)
                                                and not status.record["host_observation"].get("error"))
        if not status.record["isolation_verified"]:
            status.record.update(status="runtime_error", message="私有工坊隔离未通过")
    _discard_temporary_assets(status)
    status.record.update(finished_at=timestamp(), result_file=str(run / "result.json"))
    status.stage("finished")
    print(json.dumps(status.record, ensure_ascii=True))
    return {"passed": 0, "evidence_missing": 3}.get(status.record["status"], 2)


if __name__ == "__main__":
    raise SystemExit(main())
