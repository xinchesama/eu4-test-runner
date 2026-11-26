"""配置、日常数据指纹和独立启动层。"""

from __future__ import annotations

from dataclasses import dataclass, fields
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess


DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "config.local.json"
_MODULE_PARENTS = Path(__file__).resolve().parents
REGISTRY = _MODULE_PARENTS[min(3, len(_MODULE_PARENTS) - 1)] / "登记" / "projects.json"
LEGACY_PATHS = frozenset({"sync_script", "assets_dir", "history_dir", "gameplay_dir"})
COUNTER = "NE_dev_calls_auto"
HOOK = "common/on_actions/NE_dev_on_actions.txt"
EFFECT = "common/scripted_effects/NE_development.txt"
MOD_NAME = "canglong_test"
PROTECTED_FILES = (
    "settings.txt", "pdx_settings.txt", "gameplaysettings.txt", "continue_game.json",
    "dlc_load.json", "dlc_signature", "launcher-v2.sqlite", "launcher-v2_openbeta.sqlite",
    "messagetypes_custom.txt", "shortcuts.txt", "userdir.txt",
)
GAME_DIRS = (
    "assets", "builtin_dlc", "common", "customizable_localization", "decisions", "dlc",
    "dlc_metadata", "events", "gfx", "hints", "history", "interface", "legal_notes",
    "licenses", "localisation", "map", "missions", "music", "patchnotes", "plugins",
    "sound", "soundtrack", "tutorial", "tutorials", "tweakergui_assets", "unitpacks", "video",
)
GAME_FILES = (
    "eu4.exe", "checksum_manifest.txt", "clausewitz_branch.txt", "clausewitz_rev.txt",
    "eu4_branch.txt", "eu4_rev.txt", "EOSSDK-Win64-Shipping.dll", "nakama-cpp.dll",
    "pops_api.dll", "tbb.dll",
    "version.dll", "settings-layout.json", "social_buttons_bg.dds",
)


class EnvironmentError(RuntimeError):
    pass


def read_json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise EnvironmentError(f"JSON 根节点需要是对象：{path.name}")
    return value


def sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def write_json(path: Path, data: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _defaults() -> dict:
    defaults = {"runs_dir": DEFAULT_CONFIG.parent / "runs",
                "templates_dir": DEFAULT_CONFIG.parent / ".local" / "templates"}
    if REGISTRY.is_file():
        registry = read_json(REGISTRY)
        project = registry["projects"]["the_azure_unbound"]
        defaults.update(
            game_dir=registry["externalSources"]["vanilla"]["path"],
            daily_dir=Path(project["eu4ModTarget"]).parents[1],
            sync_script=REGISTRY.parents[1] / project["path"] / project["syncScript"],
            assets_dir=REGISTRY.parents[1] / project["modules"]["assets_map"],
            history_dir=REGISTRY.parents[1] / project["modules"]["history"],
            gameplay_dir=REGISTRY.parents[1] / project["modules"]["gameplay_ui"],
        )
    return defaults


@dataclass(frozen=True)
class Config:
    game_dir: Path
    daily_dir: Path
    sync_script: Path | None
    assets_dir: Path | None
    history_dir: Path | None
    gameplay_dir: Path | None
    runs_dir: Path
    templates_dir: Path
    startup_seconds: float = 300
    advance_seconds: float = 480
    save_seconds: float = 60

    @classmethod
    def resolve(cls, config_path: Path | None, overrides: dict) -> Config:
        path = (config_path or DEFAULT_CONFIG).resolve()
        if config_path is not None or path.is_file():
            settings = read_json(path)
        else:
            settings = {}
        allowed = {field.name for field in fields(cls)}
        unknown = (settings.keys() | overrides.keys()) - allowed
        if unknown:
            raise EnvironmentError(f"未知配置项：{', '.join(sorted(unknown))}")
        values = _defaults()
        values.update(settings)
        values.update(overrides)
        for key in allowed:
            if key.endswith("_seconds"):
                if key in values:
                    number = values[key]
                    if isinstance(number, bool) or not isinstance(number, (int, float)):
                        raise EnvironmentError(f"{key} 需要数值")
                    if not 0 < number <= 86400 or not math.isfinite(number):
                        raise EnvironmentError(f"{key} 需要有限正数")
                continue
            if key in LEGACY_PATHS and key not in values:
                values[key] = None
                continue
            if not isinstance(values.get(key), (str, Path)) or not str(values[key]).strip():
                raise EnvironmentError(f"缺少路径配置：{key}")
            base = path.parent if key in settings and key not in overrides else Path.cwd()
            values[key] = (base / Path(values[key]).expanduser()).resolve()
        return cls(**values)

    def protected_roots(self) -> tuple[Path, ...]:
        return tuple(path for path in (self.game_dir, self.daily_dir, self.assets_dir,
                                      self.history_dir, self.gameplay_dir) if path is not None)

    def verify_harmony_paths(self) -> None:
        if not (self.game_dir / "eu4.exe").is_file() or not self.daily_dir.is_dir():
            raise EnvironmentError("请检查 game_dir 的 EU4 主程序和现有日常用户目录")
        if not self.runs_dir.is_dir():
            raise EnvironmentError("请先准备私有跑次根目录")
        if any(self.runs_dir.is_relative_to(root) or root.is_relative_to(self.runs_dir)
               for root in self.protected_roots()):
            raise EnvironmentError("运行目录与只读输入或日常资料重叠")

    def verify_paths(self) -> None:
        from .desktop import REQUIRED_TEMPLATES

        for name in ("game_dir", "daily_dir", "assets_dir", "history_dir", "gameplay_dir", "templates_dir"):
            if not getattr(self, name) or not getattr(self, name).is_dir():
                raise EnvironmentError(f"{name} 不存在或不是目录")
        if self.sync_script is None:
            raise EnvironmentError("缺少路径配置：sync_script")
        for path in (self.game_dir / "eu4.exe", self.daily_dir / "settings.txt", self.sync_script,
                     self.gameplay_dir / HOOK, self.gameplay_dir / EFFECT):
            if not path.is_file():
                raise EnvironmentError(f"缺少必要文件：{path}")
        if any(self.runs_dir.is_relative_to(root) or root.is_relative_to(self.runs_dir)
               for root in self.protected_roots()):
            raise EnvironmentError("运行目录与只读输入或日常资料重叠")
        missing = [name for name in REQUIRED_TEMPLATES if not (self.templates_dir / name).is_file()]
        if missing:
            raise EnvironmentError(f"模板目录缺少 1600×900 校准素材：{', '.join(missing)}")


def protected_snapshot(daily: Path) -> dict[str, str]:
    """递归保护日常存档和日志，另加游戏、启动器配置。"""
    paths = {daily / name for name in PROTECTED_FILES}
    paths.update(daily.glob("launcher-v2*.sqlite-*"))
    for folder in ("save games", "logs"):
        paths.update((daily / folder).rglob("*"))
    return {path.relative_to(daily).as_posix(): sha256(path)
            for path in sorted(paths) if path.is_file()}


def snapshot_diff(before: dict, after: dict) -> dict:
    return {"added": sorted(after.keys() - before.keys()),
            "removed": sorted(before.keys() - after.keys()),
            "changed": sorted(name for name in before.keys() & after.keys()
                              if before[name] != after[name])}


def _settings(daily: Path) -> str:
    text = (daily / "settings.txt").read_text(encoding="utf-8-sig")
    settings = {"language": '"l_simp_chinese"', "fullScreen": "no", "borderless": "no",
                "game_ui_scale": "1.000", "autosave": '"MONTHLY"',
                "autosave_tocloud": "no", "compress_autosave": "yes", "compress_saves": "yes"}
    for key, value in settings.items():
        pattern = rf"(?m)^(\s*{re.escape(key)}\s*=)[^\r\n]*"
        text, replaced = re.subn(pattern, lambda hit: hit[1] + value, text, count=1)
        if not replaced:
            text += f"\n{key}={value}\n"
    text, replaced = re.subn(r"(?m)^([ \t]*)size=\{[^}]*\}",
                             r"\1size={\n\t\tx=1600\n\t\ty=900\n\t}", text, count=1)
    if not replaced:
        raise EnvironmentError("无法校准测试窗口大小，日常设置中没有图形 size 段")
    return text


def _steam_library(game_dir: Path) -> Path:
    """私有启动层采用签名有效的 Valve Steam 库，支持本机保留的原装副本。"""
    check = (
        "$s=Get-AuthenticodeSignature -LiteralPath $env:EU4_TEST_STEAM_CANDIDATE; "
        "if ($s.Status -eq 'Valid' -and $s.SignerCertificate.Subject -match 'Valve') "
        "{ exit 0 } else { exit 1 }"
    )
    for name in ("steam_api64.dll", "steam_api64_o.dll"):
        candidate = game_dir / name
        if not candidate.is_file():
            continue
        verdict = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", check],
            env={**os.environ, "EU4_TEST_STEAM_CANDIDATE": str(candidate)},
            capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if verdict.returncode == 0:
            return candidate
    raise EnvironmentError("找不到签名有效的 Valve steam_api64.dll，请配置可用的官方 Steam 安装")


@dataclass(frozen=True)
class PreparedRun:
    exe: Path
    user_dir: Path
    metadata: dict


def prepare(config: Config, run_dir: Path) -> PreparedRun:
    """只对新建、已确认属于本轮的目录写入。"""
    config.verify_paths()
    resolved = run_dir.resolve()
    if resolved.parent != config.runs_dir or any(resolved.is_relative_to(root) for root in config.protected_roots()):
        raise EnvironmentError("测试运行目录超出已验证的输出边界")
    work = resolved / "runtime"
    user = resolved / "profile"
    steam_api = _steam_library(config.game_dir)
    work.mkdir()
    user.mkdir()
    for name in GAME_DIRS:
        source = config.game_dir / name
        if source.is_dir():
            ignored = shutil.ignore_patterns("*.exe", "*.bat", "*.log") if name == "plugins" else None
            shutil.copytree(source, work / name, ignore=ignored)
    for name in GAME_FILES:
        source = config.game_dir / name
        if source.is_file():
            shutil.copy2(source, work / name)
    shutil.copy2(steam_api, work / "steam_api64.dll")
    # 此文件属于启动副本。CLI 参数与该配置文件指向同一个独立目录。
    (work / "userdir.txt").write_text(str(user) + "\n", encoding="utf-8")
    (user / "settings.txt").write_text(_settings(config.daily_dir), encoding="utf-8")
    gamesettings = config.daily_dir / "pdx_settings.txt"
    if gamesettings.is_file():
        text = gamesettings.read_text(encoding="utf-8-sig")
        for key, value in {"windowed_resolution": "1600x900", "display_mode": "windowed",
                           "language": "l_simp_chinese"}.items():
            text = re.sub(rf'("{key}"\s*=\s*\{{\s*value=")[^"]*',
                          lambda hit: hit[1] + value, text, count=1)
        (user / "pdx_settings.txt").write_text(text, encoding="utf-8")
    (user / "save games").mkdir()
    (user / "mod").mkdir()
    target = user / "mod" / MOD_NAME
    cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(config.sync_script),
           "-AssetsPath", str(config.assets_dir), "-HistoryPath", str(config.history_dir),
           "-GameplayPath", str(config.gameplay_dir), "-TargetModDir", str(target), "-SkipCommit"]
    with (resolved / "mod-assembly.log").open("wb") as handle:
        process = subprocess.run(cmd, stdout=handle, stderr=subprocess.STDOUT,
                                 timeout=300, creationflags=subprocess.CREATE_NO_WINDOW, check=False)
    if process.returncode:
        raise EnvironmentError(f"组装苍龙失败（退出码 {process.returncode}），见 mod-assembly.log")
    native_gate = (target / HOOK).read_text(encoding="utf-8-sig")
    if "TAU_native_active" in native_gate or COUNTER not in (target / EFFECT).read_text(encoding="utf-8-sig"):
        raise EnvironmentError("配置的玩法快照不是本用例要求的纯脚本起点")
    for name in (HOOK, EFFECT):
        if sha256(target / name) != sha256(config.gameplay_dir / name):
            raise EnvironmentError(f"暂存后关键脚本的 SHA-256 与输入不同：{name}")
    mods = [f"mod/{MOD_NAME}.mod"]
    launcher = config.daily_dir / "dlc_load.json"
    disabled = read_json(launcher).get("disabled_dlcs", []) if launcher.exists() else []
    if not isinstance(disabled, list) or any(not isinstance(value, str) for value in disabled):
        raise EnvironmentError("日常配置的 disabled_dlcs 不是字符串数组")
    write_json(user / "dlc_load.json", {"enabled_mods": mods, "disabled_dlcs": disabled})
    metadata = {"exe": sha256(work / "eu4.exe"), "mods": mods, "disabled_dlcs": disabled,
                "steam_api": {"source_name": steam_api.name, "sha256": sha256(work / "steam_api64.dll")},
                "mod_files": {name: sha256(target / name) for name in ("descriptor.mod", HOOK, EFFECT)},
                "module_revisions": {name: _revision(getattr(config, name + "_dir"))
                                     for name in ("assets", "history", "gameplay")},
                "private_bridge_present": (work / "winmm.dll").exists()}
    return PreparedRun(work / "eu4.exe", user, metadata)


def _revision(path: Path) -> str | None:
    git = shutil.which("git")
    if not git:
        return None
    result = subprocess.run([git, "-C", str(path), "rev-parse", "HEAD"], capture_output=True,
                            text=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
    return result.stdout.strip() if result.returncode == 0 else None
