"""poe2scout 參考價客戶端：僅在呼叫時查詢，結果快取於 SQLite。"""

from typing import Any
from urllib.parse import quote

import httpx

from poe2_pricer.trade.cache import SQLiteStore

BASE_URL = "https://api.poe2scout.com/poe2"
USER_AGENT = "poe2-pricer/0.1"

# poe2scout 只認得國際服聯盟名稱。
_TW_LEAGUES = {"標準模式": "Standard", "專家模式": "Hardcore"}
_TW_HARDCORE_PREFIX = "專家模式 "


class ScoutError(Exception):
    """poe2scout 查詢失敗；訊息會寫入日誌，不得包含網址、聯盟名稱或原始例外內容。"""


class ScoutClient:
    """價格一律以崇高石（exalted）計價，資料來源為國際服市場。"""

    def __init__(self, store: SQLiteStore, http: httpx.AsyncClient | None = None) -> None:
        self._store = store
        self._owns_http = http is None
        self._http = http or httpx.AsyncClient(timeout=20)

    async def __aenter__(self) -> "ScoutClient":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def _get(self, path: str) -> list[dict[str, Any]]:
        cached = self._store.get("poe2scout", path)
        if cached is not None:
            return cached
        try:
            response = await self._http.get(
                f"{BASE_URL}{path}", headers={"User-Agent": USER_AGENT}
            )
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as error:
            # 不串接原例外：其訊息含完整網址。
            raise ScoutError(f"poe2scout 回應 HTTP {error.response.status_code}") from None
        except httpx.HTTPError as error:
            raise ScoutError(f"無法連線至 poe2scout：{type(error).__name__}") from None
        except ValueError:
            raise ScoutError("poe2scout 回應格式不符") from None
        if not isinstance(data, list):
            raise ScoutError("poe2scout 回應格式不符")
        self._store.set("poe2scout", path, data)
        return data

    async def get_leagues(self) -> list[dict[str, Any]]:
        return await self._get("/Leagues")

    async def _resolve_league(self, league: str) -> str:
        """將台服聯盟名稱換成國際服名稱；賽季聯盟對應到目前賽季。"""
        if league.isascii():
            return league
        if league in _TW_LEAGUES:
            return _TW_LEAGUES[league]
        hardcore = league.startswith(_TW_HARDCORE_PREFIX)
        for entry in await self.get_leagues():
            if entry.get("IsCurrent") and entry["Value"].startswith("HC ") == hardcore:
                return entry["Value"]
        raise ScoutError("poe2scout 找不到對應聯盟")

    async def get_items(self, league: str) -> list[dict[str, Any]]:
        """聯盟內所有通貨與傳奇的目前參考價（單一請求）。"""
        name = await self._resolve_league(league)
        return await self._get(f"/Leagues/{quote(name, safe='')}/Items")

    async def get_currency_rates(self, league: str) -> dict[str, float]:
        """通貨代碼（與 trade2 相同，如 `divine`）對崇高石的匯率。"""
        rates = {
            item["ApiId"]: float(item["CurrentPrice"])
            for item in await self.get_items(league)
            if item.get("ApiId") and item.get("CurrentPrice")
        }
        rates["exalted"] = 1.0
        return rates

    async def get_unique_price(
        self, league: str, name: str, base_type: str | None = None
    ) -> float | None:
        """傳奇物品參考價（崇高石）；英文名稱、不分大小寫，查無則為 None。"""
        matches = [
            item
            for item in await self.get_items(league)
            if (item.get("Name") or "").casefold() == name.strip().casefold()
            and item.get("CurrentPrice")
        ]
        if base_type and len(matches) > 1:
            base = base_type.strip().casefold()
            matches = [i for i in matches if (i.get("Type") or "").casefold() == base]
        return float(matches[0]["CurrentPrice"]) if len(matches) == 1 else None
