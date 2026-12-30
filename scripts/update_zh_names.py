"""手動更新 `zh_tw_names.json`（繁中 ↔ 英文名稱對照）；應用程式不會執行本腳本。

用法：uv run python scripts/update_zh_names.py

雙語名稱取自下列開源專案匯出的遊戲檔案（皆為 MIT 授權），以遊戲內部 ID 配對：
- https://github.com/repoe-fork/poe2
- https://github.com/Kvan7/Exiled-Exchange-2（補足前者缺少或拼法不同的項目）

只收錄國際服官方物品表存在的英文名稱，拼法因此與市集完全一致。
來源內容相同時輸出必定相同：所有候選都依固定順序處理，衝突的取捨規則見 `build_names`。
"""

import json
import sys
from collections import defaultdict
from typing import Any

import httpx

from poe2_pricer.appraiser.zh_names import NAMES_PATH, ZhNames
from poe2_pricer.trade.trade2_client import HOSTS, USER_AGENT

REPOE = "https://repoe-fork.github.io/poe2"
EXCHANGE = (
    "https://raw.githubusercontent.com/Kvan7/Exiled-Exchange-2/master"
    "/renderer/public/data/cmn-Hant/items.ndjson"
)
NOT_EQUIPMENT = {"currency", "gem", "wombgift"}

Names = dict[str, list[str]]  # 英文 → 繁中候選，依來源優先順序


def load_bilingual(http: httpx.Client) -> tuple[Names, Names]:
    """（傳奇, 基底）。"""
    uniques: Names = defaultdict(list)
    bases: Names = defaultdict(list)
    for names, kind in ((uniques, "uniques"), (bases, "base_items")):
        english, chinese = (
            http.get(f"{REPOE}/{folder}{kind}.min.json").raise_for_status().json()
            for folder in ("", "Traditional%20Chinese/")
        )
        for key in sorted(english.keys() & chinese.keys()):
            names[english[key]["name"]].append(chinese[key]["name"])
    for line in http.get(EXCHANGE).raise_for_status().text.splitlines():
        entry = json.loads(line) if line.strip() else {}
        if entry.get("name"):
            names = uniques if entry["namespace"] == "UNIQUE" else bases
            names[entry["refName"]].append(entry["name"])
    return uniques, bases


def build_names(
    uniques: Names, bases: Names, official: dict[str, list[dict[str, Any]]]
) -> dict[str, Any]:
    """由雙語候選與兩個伺服器的官方物品表產生對照表，並印出所有衝突與推定。

    譯名不一致時優先採用台服官方物品表也有的名稱，其中取出現最多次者，次數相同時依來源順序
    （repoe 先於 Exchange，同一來源內依內部 ID 排序）。推定的傳奇另外列在 `inferred`，查價時才能提醒使用者確認。
    """
    unique_bases: dict[str, dict[str, set[str]]] = {realm: {} for realm in official}
    groups: dict[str, set[str]] = {"equipment": set(), "others": set()}
    tw_names: set[str] = set()
    for realm, items in official.items():
        for group in items:
            for entry in group["entries"]:
                if name := entry.get("name"):
                    unique_bases[realm].setdefault(name, set()).add(entry["type"])
                if realm == "intl":
                    kind = "others" if group["id"] in NOT_EQUIPMENT else "equipment"
                    groups[kind].add(entry["type"])
                else:
                    tw_names |= {entry["type"], entry.get("name", "")}

    def choose(names: Names, wanted: set[str]) -> dict[str, str]:
        chosen = {}
        for english in sorted(wanted):
            if options := [name for name in names.get(english, ()) if not name.isascii()]:
                listed = [name for name in options if name in tw_names]
                candidates = listed or options
                chosen[english] = max(candidates, key=candidates.count)
                if len(set(options)) > 1:
                    reason = "台服物品表" if listed else "來源"
                    print(
                        f"譯名不一致：{english} {sorted(set(options))}"
                        f" → {chosen[english]}（依{reason}）"
                    )
        return chosen

    data: dict[str, Any] = {
        "uniques": choose(uniques, set(unique_bases["intl"])),
        "equipment": choose(bases, groups["equipment"]),
        "others": choose(bases, groups["others"] - groups["equipment"]),
    }
    table = ZhNames.build(data)
    inferred: dict[str, str] = {}
    for chinese in sorted(unique_bases["tw"]):
        if table.unique(chinese):
            continue
        english = table.infer_unique(chinese, unique_bases["tw"], unique_bases["intl"])
        if english in inferred:
            print(f"推定衝突：{chinese} → {english} 已推定為 {inferred[english]}，略過")
            continue
        print(f"依基底推定：{chinese} → {english}")
        if english:
            inferred[english] = chinese
    data["uniques"] |= inferred
    data["inferred"] = sorted(inferred)

    for group, wanted in (("uniques", set(unique_bases["intl"])), *groups.items()):
        missing = sorted(wanted - data["uniques"].keys() - data["equipment"].keys()
                         - data["others"].keys())  # fmt: skip
        print(f"{group}：{len(data[group])} 筆，國際服未涵蓋 {len(missing)} 筆 {missing[:20]}")
    return data


def main() -> None:
    with httpx.Client(
        headers={"User-Agent": USER_AGENT}, timeout=60, follow_redirects=True
    ) as http:
        uniques, bases = load_bilingual(http)
        official: dict[str, list[dict[str, Any]]] = {
            realm: http.get(f"{host}/api/trade2/data/items").raise_for_status().json()["result"]
            for realm, host in HOSTS.items()
        }
    data = build_names(uniques, bases, official)
    if not all(data[group] for group in ("uniques", "equipment", "others")):
        sys.exit("來源資料不完整，未寫入")
    NAMES_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
