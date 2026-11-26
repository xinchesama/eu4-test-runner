"""Windows 实机入口以及可移植的离线回放入口。"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys

from .environment import Config, EnvironmentError, read_json
from .evidence import CASE_ID, evaluate, exit_code
from .media import MediaPolicy
from .windows import GameLock, HostError, desktop_status, eu4_processes


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m eu4_test", description="EU4 实机测试和离线证据回放")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, description in (("doctor", "只读检查实机运行前置"), ("run", "独占运行实机用例"),
                              ("replay", "离线重读运行证据")):
        sub = commands.add_parser(name, help=description)
        sub.add_argument("--json", action="store_true", help="输出可供程序读取的 JSON")
        if name == "replay":
            sub.add_argument("directory", type=Path)
            continue
        sub.add_argument("--config", type=Path)
        for key in ("game-dir", "daily-dir", "sync-script", "assets-dir", "history-dir",
                    "gameplay-dir", "runs-dir", "templates-dir"):
            sub.add_argument(f"--{key}", type=Path)
        for key in ("startup-seconds", "advance-seconds", "save-seconds"):
            sub.add_argument(f"--{key}", type=float)
        sub.add_argument("--reuse-runtime", type=Path, help="现有私有 Harmony 基准")
        if name == "run":
            sub.add_argument("case", choices=[CASE_ID])
            sub.add_argument("--screenshots", action="store_true", help="仅采集菜单及开局关键截图")
            sub.add_argument("--media-config", type=Path, help="本局观战、录屏范围和 AI 高光配置")
            sub.add_argument("--capture-core", type=Path, help="经核对的私有画面 Harmony core")
            sub.add_argument("--require-idle-host", action="store_true", help="验收时要求宿主无用户输入和窗口变化")
    return parser


def _baseline(config: Config, requested: Path | None) -> Path:
    if requested is not None:
        return requested.absolute()
    candidates = [item for item in config.runs_dir.iterdir()
                  if item.is_dir() and (item / ".runtime-reusable").is_file()]
    if len(candidates) != 1:
        raise ValueError("未找到唯一已标记的私有 Harmony 基准，请用 --reuse-runtime 指定")
    return candidates[0]


def _doctor(config: Config, source: Path) -> dict:
    from .harmony_runner import CLI, steam_ready
    from .shared_runtime import verify_harmony_baseline

    current_desktop = desktop_status()
    existing = eu4_processes()
    if existing:
        raise HostError(f"检测到已有 EU4 进程：{existing}")
    with GameLock():
        if not CLI.is_file() or not steam_ready():
            raise HostError("需要可用的 Harmony CLI 以及已登录的 Steam")
        baseline, _, _ = verify_harmony_baseline(config.runs_dir, source)
        return {"status": "passed", "exit_code": 0, "desktop": current_desktop,
                "game_processes": existing, "runtime": str(baseline / "runtime"),
                "runs_dir": str(config.runs_dir), "message": "私有实机前置通过"}


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "replay":
            directory = args.directory.resolve()
            result = evaluate(directory, read_json(directory / "result.json"))
        else:
            config = Config.resolve(args.config, {
                key: value for key, value in vars(args).items()
                if key not in {"command", "json", "config", "case", "reuse_runtime", "screenshots",
                               "media_config", "capture_core", "require_idle_host"}
                and value is not None
            })
            source = _baseline(config, args.reuse_runtime)
            config.verify_harmony_paths()
            if args.command == "doctor":
                result = _doctor(config, source)
            else:
                from .harmony_runner import run_harmony

                directory = config.runs_dir / (datetime.now().strftime("%Y%m%d-%H%M%S") + "-harmony")
                media = MediaPolicy.parse(read_json(args.media_config)) if args.media_config else None
                result = run_harmony(config, directory, source, screenshots=args.screenshots,
                                     media=media, capture_core=args.capture_core,
                                     require_idle=args.require_idle_host)
    except (HostError, EnvironmentError, OSError, ValueError, KeyError, ImportError, RuntimeError) as err:
        result = {"status": "evidence_missing" if args.command == "replay" else "runtime_error",
                  "message": str(err)}
        result["exit_code"] = exit_code(result)
    if args.json:
        print(json.dumps(result, ensure_ascii=True))
    else:
        print(result.get("message", result["status"]))
        if "result_file" in result:
            print(result["result_file"])
    return exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
