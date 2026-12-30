"""繁體中文 → 國際服英文名稱對照；資料隨套件打包，查詢時不連網。

`zh_tw_names.json` 由 `scripts/update_zh_names.py` 手動產生，格式為「英文 → 繁中」：
英文名稱在國際服是唯一的，少數不同物品的繁中譯名則會相同。
`inferred` 列出其中由腳本依基底推定的英文傳奇名稱。
"""

import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

NAMES_PATH = Path(__file__).with_name("zh_tw_names.json")


def _key(name: str) -> str:
    """忽略空白與全形、半形差異。"""
    return re.sub(r"\s", "", unicodedata.normalize("NFKC", name))


def _invert(names: Mapping[str, str]) -> dict[str, tuple[str, ...]]:
    found: dict[str, tuple[str, ...]] = {}
    for english, chinese in names.items():
        found[_key(chinese)] = (*found.get(_key(chinese), ()), english)
    return found


@dataclass(frozen=True)
class ZhNames:
    """各查詢都回傳所有可能的英文名稱；查無時為空。"""

    _uniques: dict[str, tuple[str, ...]]
    _equipment: dict[str, tuple[str, ...]]
    _others: dict[str, tuple[str, ...]]  # 通貨、寶石等
    _equipment_lengths: tuple[int, ...]  # 已收錄裝備基底的名稱長度，由長到短
    _inferred: frozenset[str]  # 更新腳本依基底推定、非雙語來源直接收錄的英文傳奇名稱

    @classmethod
    def build(cls, data: Mapping[str, Any]) -> "ZhNames":
        uniques, equipment, others = (
            _invert(data[group]) for group in ("uniques", "equipment", "others")
        )
        lengths = tuple(sorted({len(key) for key in equipment if key}, reverse=True))
        return cls(uniques, equipment, others, lengths, frozenset(data.get("inferred", ())))

    def unique(self, name: str) -> tuple[str, ...]:
        return self._uniques.get(_key(name), ())

    def shared_uniques(self) -> list[str]:
        """繁中譯名與其他傳奇相同的英文名稱。"""
        return sorted(name for names in self._uniques.values() if len(names) > 1 for name in names)

    def is_inferred(self, english: str) -> bool:
        return english in self._inferred

    def base(self, name: str) -> tuple[str, ...]:
        key = _key(name)
        return self._equipment.get(key, ()) + self._others.get(key, ())

    def magic_base(self, name: str) -> tuple[str, ...]:
        """繁中魔法物品的基底固定在名稱結尾（「極地的七鰓鰻之暴君重劍」），取最長的一個。

        只檢查已收錄的長度，因此查找次數固定，不隨輸入長度增加。
        """
        key = _key(name)
        for length in self._equipment_lengths:
            if length <= len(key) and (found := self._equipment.get(key[-length:])):
                return found
        return ()

    def infer_unique(
        self, name: str, tw: Mapping[str, set[str]], intl: Mapping[str, set[str]]
    ) -> str | None:
        """以兩個伺服器的官方物品表（傳奇名稱 → 基底）推定對照表尚未收錄的傳奇。

        只有在同一基底上，兩邊都恰好剩下一個未收錄的傳奇時才視為同一件。
        """
        def english_bases(chinese_bases: set[str]) -> set[str]:
            return {english for base in chinese_bases for english in self.base(base)}

        key = _key(name)
        own = {
            base
            for chinese, bases in tw.items()
            if _key(chinese) == key
            for base in english_bases(bases)
        }
        listed = {english for names in self._uniques.values() for english in names}
        chinese_left = [
            chinese
            for chinese, bases in tw.items()
            if not self.unique(chinese) and english_bases(bases) & own
        ]
        english_left = [
            english for english, bases in intl.items() if english not in listed and bases & own
        ]
        return english_left[0] if len(chinese_left) == len(english_left) == 1 else None


@cache
def load_zh_names() -> ZhNames:
    return ZhNames.build(json.loads(NAMES_PATH.read_text(encoding="utf-8")))
