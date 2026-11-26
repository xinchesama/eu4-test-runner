"""read_save 的离线合成样例：不接触游戏或真实存档。"""

from __future__ import annotations

import io
import struct
import tempfile
import unittest
import zipfile
from decimal import Decimal
from pathlib import Path

from eu4_test.saves import SaveError, SaveObservation, read_save


_TEMPLATE = """\
date=1444.11.11
player="MNG"
name="Ming"
player_countries={
    "MNG"
}
countries={
    MNG={
        name="Ming"
        variables={
            NE_dev_calls_auto=__COUNTER__
        }
    }
    FRA={
        variables={
            NE_dev_calls_auto=99.000
        }
    }
}
provinces={
    1={
        name="Beijing"
        variables={
            NE_dev_calls_auto=999.000
        }
    }
}
"""


def _save_text(counter: str = "12.000") -> str:
    return _TEMPLATE.replace("__COUNTER__", counter)


class SaveReadTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def _write(self, text: str, name: str = "save.eu4") -> Path:
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def _write_zip(self, gamestate: str, meta: str | None = None) -> Path:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
            if meta is not None:
                archive.writestr("meta", meta)
            archive.writestr("gamestate", gamestate)
        path = self.dir / "save.eu4.zip"
        path.write_bytes(buf.getvalue())
        return path

    # -- 纯文本 -------------------------------------------------------------

    def test_plain_text_uses_only_mng_counter(self) -> None:
        obs = read_save(self._write(_save_text()))
        self.assertEqual(
            obs, SaveObservation("1444.11.11", "MNG", Decimal("12.000"))
        )

    def test_quotes_escapes_and_comments_are_not_counters(self) -> None:
        text = r'''# 整行注释
date="1444.11.11"  # 行尾注释
player="MNG"
name="Dai \"Ming\""
// NE_dev_calls_auto=777
player_countries={
    "MNG"
}
countries={
    MNG={
        name="Dai \"Ming\""
        variables={
            # NE_dev_calls_auto=888
            NE_dev_calls_auto="12.000"
        }
    }
}
'''
        obs = read_save(self._write(text))
        self.assertEqual(obs.date, "1444.11.11")
        self.assertEqual(obs.player, "MNG")
        self.assertEqual(obs.counter, Decimal("12.000"))

    def test_other_country_counter_is_not_used(self) -> None:
        text = """\
date=1444.11.11
player="MNG"
player_countries={"MNG"}
countries={
    MNG={}
    FRA={variables={NE_dev_calls_auto=99.000}}
}
provinces={
    1={variables={NE_dev_calls_auto=999.000}}
}
"""
        obs = read_save(self._write(text))
        self.assertIsNone(obs.counter)

    def test_nested_variables_are_not_used_as_country_counter(self) -> None:
        text = """\
date=1444.11.11
player="MNG"
countries={
    MNG={
        name="Ming"
        history={variables={NE_dev_calls_auto=5.000}}
    }
}
"""
        obs = read_save(self._write(text))
        self.assertIsNone(obs.counter)

    def test_missing_target_country_raises(self) -> None:
        text = """\
date=1444.11.11
player="MNG"
countries={FRA={variables={NE_dev_calls_auto=99.000}}}
"""
        with self.assertRaises(SaveError):
            read_save(self._write(text))

    def test_agreeing_duplicate_counter_is_accepted(self) -> None:
        text = _save_text(counter="12.000\n            NE_dev_calls_auto=12.000")
        obs = read_save(self._write(text))
        self.assertEqual(obs.counter, Decimal("12.000"))

    def test_conflicting_duplicate_counter_raises(self) -> None:
        text = _save_text(counter="12.000\n            NE_dev_calls_auto=13.000")
        with self.assertRaises(SaveError):
            read_save(self._write(text))

    def test_duplicate_country_blocks_with_same_value(self) -> None:
        text = """\
date=1444.11.11
player="MNG"
countries={MNG={variables={NE_dev_calls_auto=12.000}}}
countries={MNG={variables={NE_dev_calls_auto=12.000}}}
"""
        obs = read_save(self._write(text))
        self.assertEqual(obs.counter, Decimal("12.000"))

    def test_missing_date_raises(self) -> None:
        text = _save_text().replace("date=1444.11.11\n", "")
        with self.assertRaises(SaveError):
            read_save(self._write(text))

    def test_invalid_date_raises(self) -> None:
        text = _save_text().replace("date=1444.11.11", "date=not-a-date")
        with self.assertRaises(SaveError):
            read_save(self._write(text))

    def test_conflicting_duplicate_date_raises(self) -> None:
        text = "date=1444.11.11\ndate=1445.1.1\nplayer=\"MNG\"\n" \
               "countries={MNG={variables={NE_dev_calls_auto=12.000}}}\n"
        with self.assertRaises(SaveError):
            read_save(self._write(text))

    def test_player_falls_back_to_single_player_country(self) -> None:
        text = _save_text().replace('player="MNG"\n', "")
        obs = read_save(self._write(text))
        self.assertEqual(obs.player, "MNG")

    def test_name_is_not_used_as_player(self) -> None:
        text = """\
date=1444.11.11
name="Ming"
player="MNG"
countries={MNG={variables={NE_dev_calls_auto=12.000}}}
"""
        obs = read_save(self._write(text))
        self.assertEqual(obs.player, "MNG")

    def test_player_countries_conflict_raises(self) -> None:
        text = """\
date=1444.11.11
player="MNG"
player_countries={"FRA"}
countries={MNG={variables={NE_dev_calls_auto=12.000}}}
"""
        with self.assertRaises(SaveError):
            read_save(self._write(text))

    def test_missing_player_and_player_countries_raises(self) -> None:
        text = _save_text().replace('player="MNG"\n', "")
        text = text.replace('player_countries={\n    "MNG"\n}\n', "")
        with self.assertRaises(SaveError):
            read_save(self._write(text))

    def test_truncated_object_raises(self) -> None:
        text = "date=1444.11.11\nplayer=\"MNG\"\ncountries={\n MNG={\n" \
               " variables={\n  NE_dev_calls_auto=12.000\n"
        with self.assertRaises(SaveError):
            read_save(self._write(text))

    def test_unterminated_quote_raises(self) -> None:
        text = 'date=1444.11.11\nplayer="MNG\ncountries={MNG={}}\n'
        with self.assertRaises(SaveError):
            read_save(self._write(text))

    def test_missing_file_raises(self) -> None:
        with self.assertRaises(SaveError):
            read_save(self.dir / "missing.eu4")

    # -- 压缩档 -------------------------------------------------------------

    def test_native_zip_uses_meta_and_gamestate_at_their_native_locations(self) -> None:
        path = self._write_zip(
            'EU4txt\nstart_date=1444.11.11\nplayers_countries={"Player" "MNG"}\n'
            'countries={MNG={variables={NE_dev_calls_auto=4.000}}}\n',
            'EU4txt\ndate=1445.2.1\nplayer="MNG"\nchecksum="abcd"\n'
            'campaign_id="xyz"\nmods_enabled_names={{filename="mod/canglong_test.mod" name="test"}}\n'
            'dlc_enabled={"Mandate of Heaven" "Dharma"}\n'
            'savegame_version={ first=1 second=37 third=5 forth=0 }\n',
        )
        obs = read_save(path)
        self.assertEqual((obs.date, obs.player, obs.counter), ("1445.2.1", "MNG", Decimal("4")))
        self.assertEqual((obs.start_date, obs.checksum, obs.version), ("1444.11.11", "abcd", "1.37.5.0"))
        self.assertEqual((obs.campaign_id, obs.mods, obs.dlcs),
                         ("xyz", ("mod/canglong_test.mod",), ("Mandate of Heaven", "Dharma")))

    def test_corrupt_deflate_is_a_save_error(self) -> None:
        path = self._write_zip(_save_text())
        payload = bytearray(path.read_bytes())
        name_size, extra_size = struct.unpack_from("<HH", payload, 26)
        payload[30 + name_size + extra_size] = 0xFF
        path.write_bytes(payload)
        with self.assertRaises(SaveError):
            read_save(path)

    def test_zip_requires_meta_and_gamestate_to_agree(self) -> None:
        path = self._write_zip(
            _save_text(),
            '{\n  "date": "1444.11.11",\n  "player": "MNG"\n}\n',
        )
        obs = read_save(path)
        self.assertEqual(
            obs, SaveObservation("1444.11.11", "MNG", Decimal("12.000"))
        )

    def test_zip_nested_members_are_found(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("save/meta", '{"date":"1444.11.11","player":"MNG"}')
            archive.writestr("save/gamestate", _save_text())
        path = self.dir / "save.eu4.zip"
        path.write_bytes(buf.getvalue())
        obs = read_save(path)
        self.assertEqual(obs.date, "1444.11.11")
        self.assertEqual(obs.player, "MNG")

    def test_zip_meta_date_conflict_raises(self) -> None:
        path = self._write_zip(
            _save_text(), '{"date": "1444.12.11", "player": "MNG"}'
        )
        with self.assertRaises(SaveError):
            read_save(path)

    def test_zip_meta_player_conflict_raises(self) -> None:
        path = self._write_zip(
            _save_text(), '{"date": "1444.11.11", "player": "FRA"}'
        )
        with self.assertRaises(SaveError):
            read_save(path)

    def test_zip_without_gamestate_raises(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("meta", '{"date":"1444.11.11","player":"MNG"}')
        path = self.dir / "save.eu4.zip"
        path.write_bytes(buf.getvalue())
        with self.assertRaises(SaveError):
            read_save(path)

    def test_zip_without_meta_uses_gamestate(self) -> None:
        path = self._write_zip(_save_text())
        obs = read_save(path)
        self.assertEqual(
            obs, SaveObservation("1444.11.11", "MNG", Decimal("12.000"))
        )


if __name__ == "__main__":
    unittest.main()
