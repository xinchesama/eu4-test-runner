"""对已结束跑次的游戏副本做文件级去重，保持原有证据路径。"""
from __future__ import annotations

import argparse
from collections import defaultdict
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import shutil
import stat
from uuid import uuid4
from zipfile import BadZipFile, ZipFile


RUN = re.compile(r"\d{8}-\d{6}-(?:[0-9a-f]{8}|harmony|wsl)\Z")
REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def is_reparse(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & REPARSE)


def fingerprint(path):
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def sha256(path):
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def archived_bases(root, keep):
    bases = {"runtime": [], "profile/mod": []}
    for run in sorted(root.iterdir()):
        if not RUN.fullmatch(run.name) or run.name in keep or not run.is_dir() or is_reparse(run.lstat()):
            continue
        result = run / "result.json"
        if (run / ".runtime-reusable").exists() or not result.is_file() or is_reparse(result.lstat()):
            continue
        try:
            record = json.loads(result.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValueError):
            continue
        if not isinstance(record, dict) or record.get("status") not in {
            "passed", "assertion_failed", "runtime_error", "evidence_missing"
        }:
            continue
        for relative, peers in bases.items():
            base = run / relative
            if base.is_dir() and not any(is_reparse(path.lstat()) for path in (base, base.parent)):
                peers.append(base)
    return bases.values()


def duplicate_candidates(root, keep):
    """只保留当前目录下同名的文件分组，避免在内存中索引数十万条路径。"""
    pending = [peers for peers in archived_bases(root, keep) if len(peers) > 1]
    while pending:
        children = defaultdict(list)
        files = defaultdict(list)
        for folder in pending.pop():
            with os.scandir(folder) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    if is_reparse(info):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        children[entry.name].append(Path(entry.path))
                    elif stat.S_ISREG(info.st_mode) and info.st_size:
                        path = Path(entry.path)
                        if path.name.lower() in {"userdir.txt", "dlc_load.json"} or path.suffix.lower() in {".log", ".tmp"}:
                            continue
                        files[(entry.name, info.st_size, info.st_mtime_ns)].append(path)
        pending.extend(peers for peers in children.values() if len(peers) > 1)
        yield from (entries for entries in files.values() if len(entries) > 1)


def replace_duplicate(source, source_id, path, old):
    """先创建已验证的链接，然后原子替换一个地址。"""
    temporary = path.with_name(".dedup-" + uuid4().hex)
    try:
        os.link(source, temporary)
        if fingerprint(temporary) != source_id or fingerprint(path) != old:
            return False
        os.replace(temporary, path)
        return True
    finally:
        temporary.unlink(missing_ok=True)


def compact(root, keep, *, apply=False):
    free_before = shutil.disk_usage(root).free
    links = verified = reclaimed = failures = 0
    for entries in duplicate_candidates(root, keep):
        files = []
        for path in entries:
            try:
                info = path.lstat()
                if not is_reparse(info) and stat.S_ISREG(info.st_mode):
                    files.append((path, info, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)))
            except OSError:
                failures += 1
        if len({old[:2] for _, _, old in files}) < 2:
            continue
        by_hash = {}
        seen = {}
        for path, info, old in files:
            try:
                identity = old[:2]
                digest = seen.get(identity)
                if digest is None:
                    digest = sha256(path)
                    if old != fingerprint(path):
                        continue
                    seen[identity] = digest
                source, source_id = by_hash.setdefault(digest, (path, old))
                if source_id[:2] == identity:
                    continue
                verified += 1
                if apply and replace_duplicate(source, source_id, path, old):
                    links += 1
                    if info.st_nlink == 1:
                        reclaimed += info.st_size
            except OSError:
                failures += 1
    return {"root": str(root), "kept_runs": sorted(keep), "verified_duplicate_files": verified,
            "links_written": links, "original_file_bytes_replaced": reclaimed,
            "free_before_bytes": free_before, "free_after_bytes": shutil.disk_usage(root).free,
            "filesystem_errors": failures, "applied": apply}


def retire_scratch(root: Path, run_dir: Path) -> dict:
    """只回收本轮自建的运行层和组装模组，保留用户目录与验收证据。"""
    if (not RUN.fullmatch(run_dir.name) or run_dir.resolve().parent != root.resolve()
            or is_reparse(run_dir.lstat()) or (run_dir / ".runtime-reusable").exists()):
        raise ValueError("无法确认临时游戏的路径归属")
    reclaimed = []
    errors = {}
    for name in ("runtime", "profile/mod"):
        path = run_dir / name
        try:
            if path.resolve() != run_dir.resolve() / name:
                errors[name] = "临时目录被重定向"
            elif path.exists():
                if is_reparse(path.lstat()) or is_reparse(path.parent.lstat()):
                    errors[name] = "临时目录包含重解析入口"
                    continue
                shutil.rmtree(path)
                reclaimed.append(name)
        except OSError as error:
            errors[name] = str(error)
    return {"removed": reclaimed, "errors": errors}


def smaller_matching_save(original, candidates):
    """比较游戏 ZIP 内的数据，只选择成员内容完全相同的更小存档。"""
    def inventory(archive):
        files = {entry.filename: (entry.file_size, entry.CRC) for entry in archive.infolist()}
        if len(files) != len(archive.infolist()) or "gamestate" not in files:
            raise BadZipFile("存档成员不完整")
        return files

    def payload(archive, names):
        checksums = {}
        for name in names:
            with archive.open(name) as handle:
                checksums[name] = file_digest(handle, "sha256").hexdigest()
        return checksums

    try:
        limit = original.stat().st_size
        with ZipFile(original) as source:
            inventory_before = inventory(source)
            contents = None
            for candidate in sorted(candidates, key=lambda path: path.stat().st_size):
                if candidate.stat().st_size >= limit:
                    break
                try:
                    with ZipFile(candidate) as alternate:
                        if inventory(alternate) != inventory_before:
                            continue
                        if contents is None:
                            contents = payload(source, inventory_before)
                        if payload(alternate, inventory_before) == contents:
                            return candidate, contents
                except (OSError, BadZipFile):
                    continue
    except (OSError, BadZipFile):
        pass
    return original, None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--keep", action="append", default=[])
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    if os.name != "nt" or root.name.casefold() != "eu4testruns":
        parser.error("只接受 Windows 上明确命名为 EU4TestRuns 的跑次根目录")
    if args.apply:
        from .windows import GameLock, eu4_processes
        with GameLock():
            if eu4_processes():
                parser.error("检测到运行中的 EU4，暂缓归档")
            result = compact(root, set(args.keep), apply=True)
    else:
        result = compact(root, set(args.keep))
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
