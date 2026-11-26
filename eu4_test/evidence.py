"""纯离线的证据验证与判定。"""

from __future__ import annotations

from pathlib import Path
import re

from .environment import read_json, sha256
from .saves import SaveError, SaveObservation, read_save


CASE_ID = "canglong-monthly-pulse"
SCHEMA = 1
START = "1444.11.11"
PLAYER = "MNG"
EXIT_CODES = {"passed": 0, "assertion_failed": 1, "runtime_error": 2, "evidence_missing": 3}
MONTH_DAYS = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


def exit_code(result: dict) -> int:
    return EXIT_CODES.get(result.get("status"), 3)


def date_key(value: str) -> tuple[int, int, int]:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,5}\.[0-9]{1,2}\.[0-9]{1,2}", value):
        raise SaveError("日期不是 EU4 年.月.日")
    year, month, day = (int(part) for part in value.split("."))
    if year < 1 or not 1 <= month <= 12 or not 1 <= day <= MONTH_DAYS[month - 1]:
        raise SaveError(f"档内日期超出 EU4 日历：{value}")
    return year, month, day


def observation_end(value: str) -> tuple[int, int, int]:
    year, month, _ = date_key(value)
    next_year, end_index = divmod(month + 1, 12)
    return year + next_year, end_index + 1, 1


def _result(record: dict, status: str, message: str, **extras) -> dict:
    return {**record, "status": status, "exit_code": EXIT_CODES[status], "message": message, **extras}


def evaluate(run_dir: Path, record: dict) -> dict:
    """重读两档；运行或隔离失败在回放时仍保留其原始判定。"""
    if record.get("schema") != SCHEMA or record.get("case") != CASE_ID or record.get("run_id") != run_dir.name:
        return _result(record, "evidence_missing", "证据版本、用例或运行目录身份不符")
    if record.get("status") == "runtime_error":
        return _result(record, "runtime_error", record.get("message", "本次实机运行失败"))
    if record.get("isolation_verified") is not True:
        return _result(record, "evidence_missing", "缺少日常目录隔离核验")
    if record.get("start_date") != START or record.get("player") != PLAYER:
        return _result(record, "evidence_missing", "缺少大明 1444.11.11 新局证据")
    try:
        snapshots = []
        for name in ("protected-before.json", "protected-after.json"):
            path = run_dir / name
            if path.resolve().parent != run_dir.resolve() or sha256(path) != record["isolation_files"][name]:
                raise SaveError("隔离指纹文件已被替换")
            snapshots.append(read_json(path))
        if snapshots[0] != snapshots[1]:
            raise SaveError("日常资料的前后指纹不同")
        before, before_hash = _open_capture(run_dir, record, "before")
        after, after_hash = _open_capture(run_dir, record, "after")
        if before_hash == after_hash:
            raise SaveError("前后档内容相同或文件身份重复")
        if before.player != PLAYER or after.player != PLAYER:
            raise SaveError("前后档均须属于玩家国家 MNG")
        if before.start_date != START or after.start_date != START:
            raise SaveError("前后档必须确认同一规定开局日期")
        if before.version != after.version:
            raise SaveError("前后档的游戏版本不一致")
        if before.campaign_id != after.campaign_id:
            raise SaveError("前后档属于不同战役")
        configured = (record.get("environment") or {}).get("mods")
        if configured and (not before.campaign_id or before.mods != tuple(configured)
                           or after.mods != tuple(configured)):
            raise SaveError("缺少同局战役 ID，或实际加载的模组顺序与测试播放集不符")
        if before.dlcs != after.dlcs:
            raise SaveError("前后档实际启用的 DLC 清单不一致")
        if date_key(before.date) < date_key(START):
            raise SaveError("基线早于规定开局日期")
        if date_key(after.date) < observation_end(before.date):
            raise SaveError("晚期档没有覆盖一个完整观察月")
        if before.counter is None or after.counter is None:
            raise SaveError("前后档须都有明确的 MNG 国级 NE_dev_calls_auto")
    except (OSError, TypeError, KeyError, ValueError, RuntimeError) as err:
        return _result(record, "evidence_missing", str(err), assertion=None)
    advanced = after.counter > before.counter
    assertion = {"expect": "after > before", "player": PLAYER, "variable": "NE_dev_calls_auto",
                 "before": {"date": before.date, "value": str(before.counter), "sha256": before_hash,
                            "save_checksum": before.checksum},
                 "after": {"date": after.date, "value": str(after.counter), "sha256": after_hash,
                           "save_checksum": after.checksum}}
    return _result(record, "passed" if advanced else "assertion_failed",
                   "月度计数有效增加" if advanced else "月度计数未增加", assertion=assertion,
                   campaign_id=before.campaign_id, effective_mods=before.mods, effective_dlcs=before.dlcs)


def _open_capture(run_dir: Path, record: dict, phase: str) -> tuple[SaveObservation, str]:
    capture = record["captures"][phase]
    relative = Path(capture["file"])
    directory = run_dir.resolve() / "saves"
    if relative.is_absolute() or ".." in relative.parts:
        raise SaveError("存档证据路径超出运行目录")
    path = (run_dir / relative).resolve()
    if path.parent != directory or path.suffix.casefold() != ".eu4":
        raise SaveError("存档证据路径必须位于本轮 saves 目录")
    if capture["run_id"] != record["run_id"] or type(capture["pid"]) is not int or capture["pid"] != record["pid"]:
        raise SaveError("存档归属与运行进程不一致")
    expected = capture["sha256"]
    actual = sha256(path)
    if actual != expected:
        raise SaveError("存档 SHA-256 与证据清单不符")
    value = read_save(path)
    if sha256(path) != actual:
        raise SaveError("存档在回放期间发生变化")
    return value, actual
