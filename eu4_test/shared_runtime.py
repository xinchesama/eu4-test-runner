"""从单一私有 Harmony 环境派生小型、可写的跑次用户目录。"""
import argparse
import json
from pathlib import Path
import re
import shutil

from .environment import MOD_NAME, read_json, sha256, write_json
from .storage import RUN, is_reparse

_MARKER = ".runtime-reusable"
_INPUTS = (
    "runtime/eu4.exe", "runtime/version.dll", "runtime/steam_api64.dll",
    "runtime/eu4-harmony/eu4_harmony_core.dll",
    "profile/dlc_load.json", f"profile/mod/{MOD_NAME}.mod",
    f"profile/mod/{MOD_NAME}/descriptor.mod",
)


def _workspace_directory(root: Path, path: Path) -> Path:
    if (not RUN.fullmatch(path.name) or path.parent.resolve() != root
            or path.is_symlink() or is_reparse(path.lstat()) or not path.is_dir()):
        raise ValueError("Harmony 跑次目录不在已验证的输出边界")
    return path.resolve()


def _input_fingerprints(source: Path) -> dict:
    digests = {}
    for name in _INPUTS:
        path = source / name
        if not path.is_file() or path.resolve(strict=True) != source / name or is_reparse(path.lstat()):
            raise ValueError(f"Harmony 基准输入不是本地普通文件：{name}")
        digests[name] = sha256(path)
    return digests


def _profile_template(source: Path) -> tuple[Path, Path]:
    plan = read_json(source / "profile/dlc_load.json")
    if plan.get("enabled_mods") != [f"mod/{MOD_NAME}.mod"]:
        raise ValueError("Harmony 基准未使用苍龙测试播放集")
    template = source / "profile"
    descriptor = template / "mod" / f"{MOD_NAME}.mod"
    paths = re.findall(r'^ *path="([^"]+)" *$', descriptor.read_text(encoding="utf-8-sig"), re.MULTILINE)
    if len(paths) != 1 or Path(paths[0]).resolve() != (template / "mod" / MOD_NAME).resolve():
        raise ValueError("苍龙描述符未指向私有基准模组")
    return template, descriptor


def baseline_dlcs(source: Path) -> list | None:
    values = read_json(source / _MARKER).get("expected_dlcs")
    prior = source / "result.json"
    if values is None and prior.is_file():
        values = read_json(prior).get("effective_dlcs")
    if values is None:
        return None
    if not isinstance(values, list) or not all(isinstance(name, str) for name in values):
        raise ValueError("基准 DLC 清单需为字符串数组")
    return values


def register_baseline(source: Path, *, seed_save: Path | None = None) -> dict:
    root = source.parent.resolve(strict=True)
    source = _workspace_directory(root, source)
    marker = source / _MARKER
    if marker.exists() or marker.is_symlink():
        raise ValueError("私有基准已有指纹文件")
    digests = _input_fingerprints(source)
    _profile_template(source)
    values = {"sha256": digests}
    if seed_save is not None:
        from .saves import read_save

        parsed = read_save(seed_save)
        if parsed.mods != (f"mod/{MOD_NAME}.mod",) or parsed.dlcs is None:
            raise ValueError("用于登记的存档缺少匹配的播放集证据")
        values["expected_dlcs"] = list(parsed.dlcs)
    write_json(marker, values)
    return values


def verify_harmony_baseline(root: Path, source: Path) -> tuple[Path, Path, Path]:
    source = _workspace_directory(root.resolve(strict=True), source)
    marker = source / _MARKER
    if not marker.is_file() or is_reparse(marker.lstat()):
        raise ValueError("需使用单独标记的 Harmony 基准")
    if read_json(marker).get("sha256") != _input_fingerprints(source):
        raise ValueError("Harmony 基准指纹发生变化")
    template, descriptor = _profile_template(source)
    if not (template / "settings.txt").is_file():
        raise ValueError("私有基准需要现有 settings.txt")
    if (source / "runtime" / "winmm.dll").exists():
        raise ValueError("纯脚本私有基准存在 winmm.dll")
    return source, template, descriptor


def stage_harmony_profile(runs_dir: Path, source: Path, run: Path) -> tuple[Path, Path]:
    """验证同卷基准并派生独立用户目录。调用方持有 GameLock。"""
    source, template, descriptor = verify_harmony_baseline(runs_dir, source)
    run = _workspace_directory(runs_dir.resolve(strict=True), run)
    if source == run:
        raise ValueError("跑次不能覆盖私有 Harmony 基准")
    profile = run / "profile"
    profile.mkdir()
    (profile / "mod").mkdir()
    (profile / "save games").mkdir()
    for name in ("settings.txt", "pdx_settings.txt", "dlc_load.json"):
        seed = template / name
        if name != "pdx_settings.txt" or seed.is_file():
            if seed.resolve(strict=True) != template / name or is_reparse(seed.lstat()):
                raise ValueError(f"基准用户设置路径发生变化：{name}")
            shutil.copyfile(seed, profile / name)
    shutil.copyfile(descriptor, profile / "mod" / descriptor.name)
    return source / "runtime", profile


def main():
    parser = argparse.ArgumentParser(description="登记现有私有基准，不复制游戏")
    parser.add_argument("baseline", type=Path)
    parser.add_argument("--seed-save", type=Path)
    options = parser.parse_args()
    print(json.dumps(register_baseline(options.baseline.absolute(), seed_save=options.seed_save),
                     ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
