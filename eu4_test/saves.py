"""读取普通 EU4 存档的可核对字段，保留作用域及重复记录校验。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path, PurePosixPath
import re
import zipfile
import zlib


class SaveError(ValueError):
    """存档不完整、格式不受支持或证据互相冲突。"""


@dataclass(frozen=True)
class SaveObservation:
    date: str
    player: str
    counter: Decimal | None
    start_date: str | None = None
    checksum: str | None = None
    version: str | None = None
    campaign_id: str | None = None
    mods: tuple[str, ...] | None = None
    dlcs: tuple[str, ...] | None = None


_DATE = re.compile(r"[0-9]{4}\.[0-9]{1,2}\.[0-9]{1,2}")
_TAG = re.compile(r"[A-Z0-9]{3}")
_QUOTE = r'"(?:[^"\\]|\\[\s\S])*"'
_COMMENT = r'#[^\r\n]*|//[^\r\n]*'
_TOKEN = re.compile(_QUOTE + "|" + _COMMENT + r'|[{}=:"\ufeff]|[^\s{}=:#"\ufeff]+')
_STRUCTURE = re.compile(_QUOTE + "|" + _COMMENT + r'|[{}"]')
_DYNAMIC = {"date", "player", "start_date", "players_countries", "player_countries", "countries", "campaign_id"}
_MAX_GAMESTATE = 1024 * 1024 * 1024
_MAX_META = 1024 * 1024


@dataclass(frozen=True)
class _Block:
    start: int
    end: int


class _ScopeReader:
    def __init__(self, text: str):
        self.text = text

    def _token(self, start: int, end: int) -> tuple[str | None, int]:
        while token := _TOKEN.search(self.text, start, end):
            value, start = token[0], token.end()
            if value == '"':
                raise SaveError("未闭合引号")
            if value != "\ufeff" and not value.startswith(("#", "//")):
                return value, start
        return None, end

    def _block(self, start: int, end: int) -> tuple[_Block, int]:
        depth = 1
        for token in _STRUCTURE.finditer(self.text, start, end):
            if token[0] == "}":
                depth -= 1
                if depth == 0:
                    return _Block(start, token.start()), token.end()
            elif token[0] == "{":
                depth += 1
            elif token[0] == '"':
                raise SaveError("未闭合引号")
        raise SaveError("存档块缺少结束符")

    def fields(self, names: set[str], block: _Block | None = None) -> dict[str, list]:
        current = block or _Block(0, len(self.text))
        pos = current.start
        found: dict[str, list] = {}
        while True:
            token, pos = self._token(pos, current.end)
            if token is None:
                return found
            if token == "{":
                _, pos = self._block(pos, current.end)
                continue
            if token in ("}", "=", ":"):
                raise SaveError("存档有不成对结构")
            operator, next_pos = self._token(pos, current.end)
            if operator not in ("=", ":"):
                continue
            value, pos = self._token(next_pos, current.end)
            if value in (None, "}", "=", ":"):
                raise SaveError("存档字段缺少取值")
            if value == "{":
                value, pos = self._block(pos, current.end)
            key = token.strip('"')
            if key in names:
                found.setdefault(key, []).append(value)

    def items(self, values: list) -> list[str]:
        items = []
        for block in values:
            if not isinstance(block, _Block):
                raise SaveError("玩家列表不是存档块")
            pos = block.start
            while True:
                token, pos = self._token(pos, block.end)
                if token is None:
                    break
                if token in ("=", ":", "{", "}"):
                    raise SaveError("玩家列表结构无效")
                items.append(token.strip('"'))
        return items

    def child_blocks(self, values: list) -> list[_Block]:
        children = []
        for block in values:
            if not isinstance(block, _Block):
                raise SaveError("模组列表不是存档块")
            pos = block.start
            while True:
                token, pos = self._token(pos, block.end)
                if token is None:
                    break
                if token != "{":
                    raise SaveError("模组列表包含无法确认的条目")
                child, pos = self._block(pos, block.end)
                children.append(child)
        return children


def _scalar(fields: dict, name: str) -> str | None:
    values = fields.get(name, [])
    if any(not isinstance(value, str) for value in values):
        raise SaveError(f"{name} 不是存档标量")
    distinct = {value.strip('"') for value in values}
    if len(distinct) > 1:
        raise SaveError(f"{name} 重复且取值冲突")
    return next(iter(distinct), None)


def _scoped(reader: _ScopeReader, blocks: list, key: str) -> list:
    values = []
    for block in blocks:
        if not isinstance(block, _Block):
            raise SaveError(f"读取 {key} 时发现非块结构")
        values.extend(reader.fields({key}, block).get(key, []))
    return values


def _read_counter(reader: _ScopeReader, fields: dict) -> Decimal | None:
    ming = _scoped(reader, fields.get("countries", []), "MNG")
    if not ming:
        raise SaveError("countries 中缺少 MNG")
    variables = _scoped(reader, ming, "variables")
    values = _scoped(reader, variables, "NE_dev_calls_auto")
    if not all(isinstance(value, str) for value in values):
        raise SaveError("计数值不是标量")
    try:
        numbers = [Decimal(value.strip('"')) for value in values]
    except InvalidOperation as err:
        raise SaveError("计数不是有效数值") from err
    if any(not number.is_finite() or number < 0 or number != number.to_integral_value()
           for number in numbers):
        raise SaveError("计数需要有限非负整数")
    distinct = set(numbers)
    if len(distinct) > 1:
        raise SaveError("计数重复且冲突")
    return next(iter(distinct), None)


def _archive_part(archive: zipfile.ZipFile, basename: str, limit: int,
                  *, required: bool) -> bytes:
    members = [part for part in archive.infolist() if PurePosixPath(part.filename).name == basename]
    if not members and not required:
        return b""
    if len(members) != 1 or members[0].file_size > limit:
        raise SaveError(f"压缩档的 {basename} 缺失、重复或超出读取上限")
    return archive.read(members[0])


def _ordinary_text(data: bytes) -> str:
    if not data or data.startswith(b"EU4bin") or b"\0" in data:
        raise SaveError("需要完整的普通文本 EU4 存档")
    # 测试所需的键、国家和数值均为 ASCII，1:1 解码兼容不同语言的名字字节。
    return data.removeprefix(b"\xef\xbb\xbf").decode("latin-1")


def _read_meta(data: bytes) -> tuple[dict, str | None, tuple | None, tuple | None]:
    if not data:
        return {}, None, None, None
    if data.lstrip().startswith(b"{"):
        meta = json.loads(data)
        if not isinstance(meta, dict):
            raise SaveError("meta 不是对象")
        return {field: [str(meta[field])] for field in ("date", "player", "checksum", "campaign_id")
                if field in meta}, None, None, None
    reader = _ScopeReader(_ordinary_text(data))
    fields = reader.fields({"date", "player", "checksum", "savegame_version", "campaign_id",
                            "mods_enabled_names", "dlc_enabled"})
    components = ["first", "second", "third", "fourth"]
    parts = [_scalar({key: _scoped(reader, fields.get("savegame_version", []), key)}, key)
             for key in components]
    if parts[-1] is None:
        parts[-1] = _scalar({"forth": _scoped(reader, fields.get("savegame_version", []), "forth")}, "forth")
    version = ".".join(parts) if all(part and part.isdecimal() for part in parts) else None
    mods = None
    if "mods_enabled_names" in fields:
        mods = tuple(_scalar(reader.fields({"filename"}, child), "filename")
                     for child in reader.child_blocks(fields["mods_enabled_names"]))
        if any(not name for name in mods):
            raise SaveError("存档模组列表中缺少描述文件名")
    dlcs = tuple(reader.items(fields["dlc_enabled"])) if "dlc_enabled" in fields else None
    return fields, version, mods, dlcs


def read_save(path: Path) -> SaveObservation:
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                game = _archive_part(archive, "gamestate", _MAX_GAMESTATE, required=True)
                meta, version, mods, dlcs = _read_meta(_archive_part(archive, "meta", _MAX_META, required=False))
        else:
            if path.stat().st_size > _MAX_GAMESTATE:
                raise SaveError("存档超出读取上限")
            game, meta, version, mods, dlcs = path.read_bytes(), {}, None, None, None
    except (OSError, zipfile.BadZipFile, zlib.error, RuntimeError, json.JSONDecodeError) as err:
        raise SaveError(f"无法打开存档：{err}") from err
    reader = _ScopeReader(_ordinary_text(game))
    fields = reader.fields(_DYNAMIC)
    date, meta_date = _scalar(fields, "date"), _scalar(meta, "date")
    if date and meta_date and date != meta_date:
        raise SaveError("meta 与 gamestate 的日期不一致")
    date = date or meta_date
    if not date or not _DATE.fullmatch(date):
        raise SaveError("缺少可确认的存档日期")
    direct, meta_player = _scalar(fields, "player"), _scalar(meta, "player")
    if direct and meta_player and direct.upper() != meta_player.upper():
        raise SaveError("meta 与 gamestate 的玩家不一致")
    players = reader.items(fields.get("players_countries", []))
    tags = {item.upper() for item in reader.items(fields.get("player_countries", [])) + players[1::2]}
    player = (direct or meta_player or (next(iter(tags)) if len(tags) == 1 else "")).upper()
    if not _TAG.fullmatch(player) or (tags and player not in tags):
        raise SaveError("缺少可确认的玩家国家，或玩家列表存在冲突")
    campaign, meta_campaign = _scalar(fields, "campaign_id"), _scalar(meta, "campaign_id")
    if campaign and meta_campaign and campaign != meta_campaign:
        raise SaveError("meta 与 gamestate 的战役身份不一致")
    return SaveObservation(date, player, _read_counter(reader, fields),
                           _scalar(fields, "start_date"), _scalar(meta, "checksum"), version,
                           campaign or meta_campaign, mods, dlcs)
