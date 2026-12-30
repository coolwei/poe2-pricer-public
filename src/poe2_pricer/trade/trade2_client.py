"""官方 trade2 市集客戶端（國際服與台服）。"""

import hashlib
import json
import logging
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import quote

import httpx

from poe2_pricer.config import Settings
from poe2_pricer.redaction import Redactor
from poe2_pricer.trade.cache import SQLiteStore
from poe2_pricer.trade.rate_limiter import RateLimitedError, RateLimiter

HOSTS = {
    "intl": "https://www.pathofexile.com",
    "tw": "https://pathofexile.tw",
}
USER_AGENT = "Mozilla/5.0 (compatible; poe2-pricer/0.1)"
FETCH_BATCH_SIZE = 10
MAX_RETRIES_429 = 2

# 台服 API 不接受英文聯盟名稱。
_TW_LEAGUES = {"Standard": "標準模式", "Hardcore": "專家模式"}

# httpcore 的 DEBUG 紀錄會印出含 Set-Cookie 的完整回應標頭。
logging.getLogger("httpcore").setLevel(logging.INFO)


class TradeAPIError(Exception):
    """trade2 API 回報錯誤或無法連線。"""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class Listing:
    id: str
    amount: float
    currency: str
    account: str
    indexed: str
    name: str
    base_type: str


@dataclass(frozen=True)
class SearchResult:
    query_id: str
    total: int
    trade_url: str
    listings: list[Listing]
    cached: bool = False


def _parse_listing(entry: dict[str, Any] | None) -> Listing | None:
    """已售出（null）或未標價的項目回傳 None。"""
    if not entry:
        return None
    listing = entry.get("listing") or {}
    price = listing.get("price") or {}
    if not price.get("amount") or not price.get("currency"):
        return None
    item = entry.get("item") or {}
    return Listing(
        id=entry["id"],
        amount=float(price["amount"]),
        currency=price["currency"],
        account=(listing.get("account") or {}).get("name") or "",
        indexed=listing.get("indexed") or "",
        name=item.get("name") or "",
        base_type=item.get("baseType") or "",
    )


class Trade2Client:
    """`limiter` 應在整個應用程式共用一份，額度才會正確累計。

    `redact` 會套用在所有上游回應，應涵蓋應用程式的全部憑證；未提供時只遮蔽本身的登入憑證。
    """

    def __init__(
        self,
        settings: Settings,
        store: SQLiteStore,
        limiter: RateLimiter,
        http: httpx.AsyncClient | None = None,
        redact: Redactor | None = None,
    ) -> None:
        self.realm = settings.poe2_realm
        self.league = self._localize_league(settings.poe2_league)
        self._session_id = settings.poe2_poesessid
        self._redact = redact or Redactor([self._session_id.get_secret_value()])
        self._store = store
        self._limiter = limiter
        self._owns_http = http is None
        self._http = http or httpx.AsyncClient(timeout=20)

    async def __aenter__(self) -> "Trade2Client":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    def _localize_league(self, league: str) -> str:
        return _TW_LEAGUES.get(league, league) if self.realm == "tw" else league

    def build_trade_url(self, query_id: str, league: str | None = None) -> str:
        """可直接在瀏覽器開啟的官方市集搜尋網址。"""
        name = self._localize_league(league) if league else self.league
        return (
            f"{HOSTS[self.realm]}/trade2/search/poe2/"
            f"{quote(name, safe='')}/{quote(query_id, safe='')}"
        )

    async def _request(
        self, method: str, path: str, *, policy: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if session_id := self._session_id.get_secret_value():
            headers["Cookie"] = f"POESESSID={session_id}"
        policy = f"{self.realm}:{policy}"
        url = f"{HOSTS[self.realm]}/api/trade2{path}"

        for _ in range(MAX_RETRIES_429 + 1):
            await self._limiter.acquire(policy)
            try:
                response = await self._http.request(method, url, headers=headers, json=body)
            except httpx.HTTPError as error:
                # 不串接原例外：其訊息或 request 可能含有 Cookie。
                raise TradeAPIError(f"無法連線至官方市集：{type(error).__name__}") from None
            self._limiter.update(policy, response.headers, response.status_code)
            if response.status_code != 429:
                return self._decode(response)
        status = self._limiter.get_status()["policies"][policy]
        raise RateLimitedError(policy, status["next_request_in"])

    def _decode(self, response: httpx.Response) -> dict[str, Any]:
        try:
            # 成功的回應也可能回顯憑證，因此在組成網址或寫入快取之前就先遮蔽。
            data = self._redact(response.json())
        except ValueError:
            data = None
        if response.is_success and isinstance(data, dict):
            return data
        error = data.get("error") if isinstance(data, dict) else None
        detail = error.get("message") if isinstance(error, dict) else None
        raise TradeAPIError(
            f"官方市集回應 HTTP {response.status_code}："
            f"{detail or '內容無法解析'}",
            response.status_code,
        )

    async def _get_data(self, kind: str) -> list[dict[str, Any]]:
        cached = self._store.get(kind, self.realm)
        if cached is not None:
            return cached
        data = (await self._request("GET", f"/data/{kind}", policy="data")).get("result")
        if not data:
            raise TradeAPIError(f"官方市集未回傳 {kind} 資料")
        self._store.set(kind, self.realm, data)
        return data

    async def get_leagues(self) -> list[dict[str, Any]]:
        """PoE 2 聯盟清單，元素含 `id` 與 `text`。"""
        return [
            league
            for league in await self._get_data("leagues")
            if league.get("realm", "poe2") == "poe2"
        ]

    async def get_stats(self) -> list[dict[str, Any]]:
        """詞綴分組清單，可直接交給 `StatMatcher`。"""
        return await self._get_data("stats")

    async def get_items(self) -> list[dict[str, Any]]:
        """物品分組清單；`entries` 含 `type`，傳奇另有 `name`。"""
        return await self._get_data("items")

    async def get_static(self) -> list[dict[str, Any]]:
        """通貨等可堆疊物品的分組清單；`entries` 含代碼 `id` 與名稱 `text`。"""
        return await self._get_data("static")

    async def search_and_fetch(
        self, payload: dict[str, Any], limit: int = 10, league: str | None = None
    ) -> SearchResult:
        """搜尋並取回前 `limit` 筆報價；每 10 個 ID 一次 fetch。"""
        if limit < 1:
            raise ValueError("limit 必須大於 0")
        name = self._localize_league(league) if league else self.league
        fingerprint = json.dumps([self.realm, name, limit, payload], sort_keys=True)
        key = hashlib.sha256(fingerprint.encode()).hexdigest()
        if cached := self._store.get("trade2", key):
            listings = [Listing(**listing) for listing in cached.pop("listings")]
            return SearchResult(**{**cached, "listings": listings, "cached": True})

        found = await self._request(
            "POST", f"/search/poe2/{quote(name, safe='')}", policy="search", body=payload
        )
        query_id = found.get("id")
        if not query_id:
            raise TradeAPIError("官方市集未回傳搜尋 ID")
        ids = (found.get("result") or [])[:limit]
        listings = []
        for start in range(0, len(ids), FETCH_BATCH_SIZE):
            batch = ",".join(ids[start : start + FETCH_BATCH_SIZE])
            fetched = await self._request(
                "GET",
                f"/fetch/{batch}?query={quote(query_id, safe='')}&realm=poe2",
                policy="fetch",
            )
            parsed = (_parse_listing(entry) for entry in fetched.get("result") or [])
            listings.extend(listing for listing in parsed if listing)

        result = SearchResult(
            query_id=query_id,
            total=found.get("total", len(ids)),
            trade_url=self.build_trade_url(query_id, name),
            listings=listings,
        )
        self._store.set("trade2", key, asdict(result))
        return result
