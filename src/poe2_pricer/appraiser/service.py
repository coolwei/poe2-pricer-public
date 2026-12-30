"""鑑價流程協調：解析輸入、查詢市集、估價並寫入歷史紀錄。

所有外部請求都由使用者的單次操作觸發，本模組不含任何背景工作。
"""

import asyncio
import logging
import math
import re
import traceback
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from poe2_pricer.appraiser.estimator import build_estimate
from poe2_pricer.appraiser.stat_matcher import (
    StatMatcher,
    is_local_mod,
    mod_type_of,
    normalize_mod_text,
    search_stats,
)
from poe2_pricer.appraiser.unique_rolls import (
    RollFilter,
    build_stat_groups,
    find_rolled_mods,
    load_unique_rolls,
    merge_filters,
    select_filters,
    to_filter,
)
from poe2_pricer.appraiser.zh_names import load_zh_names
from poe2_pricer.config import Settings
from poe2_pricer.llm.new_api_client import (
    FailedItemSpec,
    NewApiClient,
    relax_stats,
    select_key_mods_locally,
)
from poe2_pricer.parser.text_parser import MAX_ITEMS, parse_items
from poe2_pricer.redaction import Redactor
from poe2_pricer.schemas import AppraisalBatch, ItemMod, ItemSpec, PriceEstimate
from poe2_pricer.trade.cache import SQLiteStore, now_tw
from poe2_pricer.trade.rate_limiter import RateLimitedError, RateLimiter
from poe2_pricer.trade.scout_client import ScoutClient, ScoutError
from poe2_pricer.trade.trade2_client import Listing, SearchResult, Trade2Client, TradeAPIError

logger = logging.getLogger(__name__)

Realm = Literal["intl", "tw"]

LISTING_LIMIT = 20
MIN_ROLL_SAMPLES = 3  # 帶變動詞綴條件時低於此筆數，改以傳奇名稱搜尋
MAX_CONCURRENT_ITEMS = 4

_VALUES = re.compile(r"[+\-−]?\d[\d,.]*%?|\([^()]*\)$")
_CJK = re.compile(r"[\u3400-\u9fff]")
_RARITY_OPTIONS = {"Normal": "normal", "Magic": "magic", "Rare": "rare", "Unique": "unique"}
_MOD_RARITIES = {"Magic", "Rare"}
_PLAIN_RARITIES = {"Normal", "Currency", "Gem"}


@dataclass(frozen=True)
class ImageInput:
    content: bytes
    mime_type: str


class RequestedItemSpec(ItemSpec):
    """呼叫端已指定核心詞綴的物品；指定的詞綴取代自動挑選。"""

    selected_mod_texts: list[str] = []


@dataclass(frozen=True)
class _Query:
    payload: dict[str, Any]
    selected_mods: list[str]
    notes: list[str]
    lead_notes: list[str]  # 放在估價備註之前，MCP 截短時才不會消失
    fallback: dict[str, Any] | None = None  # 樣本不足時改用的寬鬆條件


@dataclass(frozen=True)
class _MarketNames:
    """市集與參考價查詢使用的名稱；顯示給使用者的仍是物品原文。"""

    name: str
    base_type: str
    notes: tuple[str, ...] = ()


class SecretInputError(ValueError):
    """輸入含有已設定的憑證；訊息可直接顯示給使用者，不含輸入內容。"""

    def __init__(self) -> None:
        super().__init__("輸入內容含有已設定的金鑰或登入憑證，為避免外洩已拒絕查詢，請檢查各欄位")


class _NotSearchable(Exception):
    """物品資訊不足以組出有意義的市集搜尋；訊息可直接顯示給使用者。"""


class _BatchContext:
    """單一批次的參考資料：每種資料只取一次，失敗結果也由批次內所有物品共用。"""

    def __init__(self, realm: Realm, league: str, *, use_llm: bool = True) -> None:
        self.realm = realm
        self.league = league
        self.use_llm = use_llm
        self._tasks: dict[str, asyncio.Task[Any]] = {}

    async def once(self, key: str, load: Callable[[], Awaitable[Any]]) -> Any:
        if key not in self._tasks:
            self._tasks[key] = asyncio.ensure_future(load())
        return await self._tasks[key]


class AppraisalService:
    """整個應用程式共用一個實例，讓兩個伺服器的查詢都累計在同一個限流器。

    `http` 供測試注入；未提供時各客戶端自行建立連線。
    """

    def __init__(
        self,
        settings: Settings,
        *,
        limiter: RateLimiter | None = None,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self.redact = Redactor(
            [
                settings.poe2_poesessid.get_secret_value(),
                settings.new_api_api_key.get_secret_value(),
            ]
        )
        self._store = store = SQLiteStore(settings.db_path, redact=self.redact)
        self._limiter = limiter or RateLimiter()
        self._llm = NewApiClient(settings, http_client=http)
        self._scout = ScoutClient(store, http)
        self._trade: dict[str, Trade2Client] = {}
        for realm in ("intl", "tw"):
            overrides: dict[str, Any] = {"poe2_realm": realm}
            if realm != settings.poe2_realm:
                # 兩個伺服器由不同業者營運，登入憑證只能送往設定中的那一個。
                overrides["poe2_poesessid"] = type(settings.poe2_poesessid)("")
            self._trade[realm] = Trade2Client(
                settings.model_copy(update=overrides), store, self._limiter, http, self.redact
            )

    async def aclose(self) -> None:
        await self._scout.aclose()
        for client in self._trade.values():
            await client.aclose()

    # --- 對外功能 ---

    async def get_leagues(self, realm: Realm) -> list[dict[str, str]]:
        return self.redact(
            [
                {"id": league["id"], "text": league.get("text") or league["id"]}
                for league in await self._trade[realm].get_leagues()
            ]
        )

    async def appraise(
        self, realm: Realm, league: str, text: str, images: Sequence[ImageInput]
    ) -> AppraisalBatch:
        """鑑價並寫入歷史；單一物品失敗只影響該項結果，不會中斷整個批次。

        輸入含憑證時拋出 `SecretInputError`，文字過長或件數過多時拋出 `TextLimitError`，
        兩者都發生在任何外部請求之前。
        """
        self._reject_secrets(league, text)
        items = parse_items(text)
        if not items and text.strip() and images:
            # 只有文字時回傳空結果即可；混合輸入則須明確指出文字沒有被採用。
            items = [_failed_item("文字 #1", "文字中沒有辨識到裝備")]
        extracted = await asyncio.gather(
            *(
                self._llm.extract_items_from_image(image.content, image.mime_type, index)
                for index, image in enumerate(images, start=1)
            )
        )
        items += [item for group in extracted for item in group]
        if (surplus := len(items) - MAX_ITEMS) > 0:
            # 截圖件數在辨識後才知道；保留前面的結果，並明確指出有多少件沒有查價。
            message = f"一次最多鑑價 {MAX_ITEMS} 件，其餘 {surplus} 件未查價，請分批處理"
            items = [*items[:MAX_ITEMS], _failed_item("超過上限", message)]

        return await self._appraise_batch(_BatchContext(realm, league), items)

    async def appraise_items(
        self, realm: Realm, league: str, items: Sequence[ItemSpec]
    ) -> AppraisalBatch:
        """鑑價已解析的物品並寫入歷史；全程不呼叫 New API，核心詞綴由指定或本地規則決定。"""
        self._reject_secrets(league, [item.model_dump() for item in items])
        return await self._appraise_batch(_BatchContext(realm, league, use_llm=False), items)

    async def search_stats(self, realm: Realm | None, keyword: str, limit: int) -> dict[str, Any]:
        """搜尋快取的官方詞綴表；未指定伺服器時依關鍵字語言選擇（兩者 stat ID 相同）。"""
        self._reject_secrets(keyword)
        realm = realm or _text_realm(keyword)
        groups = await self._trade[realm].get_stats()
        # 需掃描上萬條詞綴，移到執行緒避免卡住其他請求。
        stats = await asyncio.to_thread(search_stats, groups, keyword, limit)
        return self.redact({"realm": realm, "stats": stats})

    def _reject_secrets(self, *values: Any) -> None:
        """誤填在聯盟等欄位的憑證會被組進外部網址，因此在送出任何請求前就拒絕。"""
        if self.redact.contains_secret(values):
            raise SecretInputError

    async def _appraise_batch(
        self, context: _BatchContext, items: Sequence[ItemSpec]
    ) -> AppraisalBatch:
        slots = asyncio.Semaphore(MAX_CONCURRENT_ITEMS)

        async def run(item: ItemSpec) -> PriceEstimate:
            async with slots:
                return await self._appraise_safely(context, item)

        results = await asyncio.gather(*(run(item) for item in items))
        # 回傳的是 save_batch 遮蔽憑證後的內容，回應與歷史紀錄因此一致。
        return self._store.save_batch(
            AppraisalBatch(
                batch_id=uuid.uuid4().hex,
                created_at_tw=now_tw(),
                realm=context.realm,
                league=context.league,
                results=results,
            )
        )

    def list_history(self, limit: int = 50) -> list[AppraisalBatch]:
        return self._store.list_history(limit)

    def delete_batch(self, batch_id: str) -> bool:
        return self._store.delete_batch(batch_id)

    def rate_limit_status(self, realm: Realm) -> dict[str, Any]:
        """該伺服器市集查詢的限流狀態；`remaining`／`limit` 取自最緊的一條規則。"""
        policies = {
            name: policy
            for name, policy in self._limiter.get_status()["policies"].items()
            if name in (f"{realm}:search", f"{realm}:fetch")
        }
        retry_after = math.ceil(max((p["next_request_in"] for p in policies.values()), default=0))
        status: dict[str, Any] = {
            "message": "限流中" if retry_after else "正常",
            "limited": retry_after > 0,
            "policies": policies,
        }
        if retry_after:
            status["retry_after"] = retry_after
        if rules := [rule for policy in policies.values() for rule in policy["rules"]]:
            tightest = min(rules, key=lambda rule: rule["remaining"] / max(1, rule["max_hits"]))
            status |= {"remaining": tightest["remaining"], "limit": tightest["max_hits"]}
        return self.redact(status)  # 規則名稱來自上游標頭

    # --- 單一物品 ---

    async def _appraise_safely(self, context: _BatchContext, item: ItemSpec) -> PriceEstimate:
        if isinstance(item, FailedItemSpec):
            return _unpriced(item, "error", item.error)
        try:
            return await self._appraise_item(context, item)
        except (TradeAPIError, RateLimitedError) as error:
            return _unpriced(item, "error", str(error))
        except _NotSearchable as error:
            return _unpriced(item, "no_data", str(error))
        except Exception as error:
            # 批次邊界：例外訊息可能含外部內容，只記錄類型與程式位置。
            logger.error(
                "鑑價時發生未預期錯誤：%s\n%s",
                type(error).__name__,
                "".join(traceback.format_tb(error.__traceback__)),
            )
            return _unpriced(item, "error", "鑑價時發生內部錯誤")

    async def _appraise_item(self, context: _BatchContext, item: ItemSpec) -> PriceEstimate:
        rates = await self._rates(context)
        if item.rarity == "Currency":
            # 通貨走大量交易所，一般搜尋的報價不具代表性，因此參考價優先。
            code = await self._currency_code(context, item)
            if code and (price := rates.get(code)):
                return _reference_estimate(item, price, {} if code == "divine" else rates)
        market = await self._market_names(context, item)
        estimate = await self._estimate(context, item, market, rates)
        # 對應結果放在最前面，MCP 截短備註時才不會消失。
        note = "；".join(filter(None, (*market.notes, estimate.note)))
        return estimate.model_copy(update={"note": note})

    async def _estimate(
        self, context: _BatchContext, item: ItemSpec, market: _MarketNames, rates: dict[str, float]
    ) -> PriceEstimate:
        if item.rarity != "Unique":
            return await self._search(context, item, market, rates)

        reference = await self._unique_reference(context, market)
        if reference is None:
            return await self._search(context, item, market, rates)
        try:
            estimate = await self._search(context, item, market, rates)
        except (TradeAPIError, RateLimitedError, _NotSearchable) as error:
            return _reference_estimate(item, reference, rates, str(error))
        if estimate.status == "no_data":
            return _reference_estimate(
                item, reference, rates, estimate.note, estimate.trade_url
            )
        return _with_notes(estimate, f"poe2scout 國際服參考價約 {reference:g} 崇高石")

    async def _market_names(self, context: _BatchContext, item: ItemSpec) -> _MarketNames:
        """國際服市集只認得英文，因此將繁中名稱換成英文；其餘情況沿用原文。"""
        name, base_type = item.name, item.base_type
        if context.realm != "intl" or not _CJK.search(name + base_type):
            return _MarketNames(name, base_type)

        table = load_zh_names()
        bases: tuple[str, ...] = (base_type,)
        if _CJK.search(base_type):
            lookup = table.magic_base if item.rarity == "Magic" else table.base
            bases = lookup(base_type)
        english_base = bases[0] if len(bases) == 1 else ""

        if item.rarity == "Unique":
            notes = []
            if _CJK.search(name):
                name, inferred = await self._english_unique(context, name, bases)
                if inferred:
                    notes.append("英文名稱依基底推定，請確認是否為同一件")
            mapped = f"{name}（{english_base}）" if english_base else name
            return _MarketNames(name, english_base, (f"已自動對應英文：{mapped}", *notes))
        if english_base:
            return _MarketNames(name, english_base, (f"已自動對應英文：{english_base}",))
        if len(bases) > 1:
            problem = f"「{base_type}」同時是 {'、'.join(bases)} 的繁中譯名"
            if item.rarity in _PLAIN_RARITIES:
                raise _NotSearchable(f"{problem}，請改貼英文裝備文字")
            return _MarketNames(name, "", (problem,))
        if item.rarity in _PLAIN_RARITIES:
            raise _NotSearchable(_untranslatable("物品", base_type))
        return _MarketNames(name, "")

    async def _english_unique(
        self, context: _BatchContext, name: str, bases: tuple[str, ...]
    ) -> tuple[str, bool]:
        """（英文名稱, 是否為推定）；對照表未收錄時，才以兩個伺服器的官方物品表推定。"""
        table = load_zh_names()
        found = table.unique(name)
        if len(found) == 1:
            return found[0], table.is_inferred(found[0])
        intl = {official: on for official, on in (await self._known_items(context))[0].values()}
        if found:
            # 不同傳奇的譯名相同時以基底區分。
            found = tuple(english for english in found if intl.get(english, set()) & set(bases))
            if len(found) == 1:
                return found[0], table.is_inferred(found[0])
        else:
            try:
                tw = {
                    official: on
                    for official, on in (await self._known_items(context, "tw"))[0].values()
                }
            except (TradeAPIError, RateLimitedError) as error:
                logger.warning("無法取得台服物品表：%s", _log_reason(error))
                tw = {}
            if english := table.infer_unique(name, tw, intl):
                return english, True
        raise _NotSearchable(_untranslatable("傳奇", name))

    async def _search(
        self, context: _BatchContext, item: ItemSpec, market: _MarketNames, rates: dict[str, float]
    ) -> PriceEstimate:
        item, query = await self._build_query(context, item, market)
        found, query = await self._find(context, query)
        estimate = build_estimate(
            item,
            found.listings,
            trade_url=found.trade_url,
            selected_mods=query.selected_mods,
            rates=rates,
        )
        note = "；".join(filter(None, (*query.lead_notes, estimate.note, *query.notes)))
        return estimate.model_copy(update={"note": note})

    async def _find(
        self, context: _BatchContext, query: _Query
    ) -> tuple[SearchResult, _Query]:
        """搜尋市集；條件過嚴時放寬一次，並回傳實際採用的查詢。"""

        async def search(payload: dict[str, Any]) -> SearchResult:
            return await self._trade[context.realm].search_and_fetch(
                payload, limit=LISTING_LIMIT, league=context.league
            )

        if query.fallback is None:
            return await search(query.payload), query
        try:
            strict = await search(query.payload)
            reason = f"符合變動詞綴條件的掛單僅 {len(strict.listings)} 筆"
        except TradeAPIError as error:
            if error.status_code != 400:
                raise
            strict = None
            reason = "官方市集不接受變動詞綴條件"
        if strict and len(strict.listings) >= MIN_ROLL_SAMPLES:
            return strict, query
        try:
            relaxed = await search(query.fallback)
        except (TradeAPIError, RateLimitedError):
            if strict and strict.listings:
                return strict, query
            raise
        lead = f"{reason}，已降級為傳奇名稱搜尋"
        return relaxed, _Query(
            query.fallback, [], query.notes, [lead, *query.lead_notes]
        )

    async def _build_query(
        self, context: _BatchContext, item: ItemSpec, market: _MarketNames
    ) -> tuple[ItemSpec, _Query]:
        """組出 trade2 搜尋內容；回傳的物品已填好 `stat_id`。"""
        if item.rarity not in {"Unique"} | _MOD_RARITIES | _PLAIN_RARITIES:
            raise _NotSearchable("無法辨識物品稀有度，未進行查價")
        names, types = await self._known_items(context)
        query: dict[str, Any] = {"status": {"option": "securable"}}
        filters: dict[str, Any] = {}
        selected: list[str] = []
        notes: list[str] = []
        lead_notes: list[str] = []
        stats: list[dict[str, Any]] = []

        base_type = _resolve_base(market.base_type, item.rarity, types)
        if item.rarity == "Unique":
            if market.name.casefold() not in names:
                raise _NotSearchable("此伺服器的市集查無這個傳奇名稱")
            query["name"], bases = names[market.name.casefold()]
            if base_type in bases:
                query["type"] = base_type
            item, stats, selected, lead_notes = await self._roll_conditions(context, item, market)
        elif base_type:
            query["type"] = base_type

        if option := _RARITY_OPTIONS.get(item.rarity):
            filters["type_filters"] = {"filters": {"rarity": {"option": option}}}
            filters["misc_filters"] = {
                "filters": {"corrupted": {"option": str(item.corrupted).lower()}}
            }
        if item.rarity == "Normal" and item.item_level:
            filters["type_filters"]["filters"]["ilvl"] = {"min": item.item_level}

        if item.rarity in _MOD_RARITIES:
            item, rejected = await self._match_mods(context, item)
            if rejected:
                notes.append(f"{rejected} 個指定的 stat_id 不存在於此伺服器，已改以文字比對")
            candidates = _merge_candidates(item.mods)
            if not candidates:
                raise _NotSearchable("沒有任何詞綴能對應到官方市集，無法估價")
            chosen, missing = _requested_mods(item, candidates)
            if missing:
                notes.append(f"{missing} 條指定詞綴無法對應，未列入比對")
            if chosen:
                chosen = relax_stats(item, chosen)
            elif context.use_llm:
                chosen = await self._llm.select_key_mods(item, candidates)
            else:
                chosen = select_key_mods_locally(item, candidates)
            selected = [stat["text"] for stat in chosen]
            query["stats"] = [
                {
                    "type": "and",
                    "filters": [
                        {"id": stat["id"], "value": {"min": stat["min"]}}
                        if "min" in stat
                        else {"id": stat["id"]}
                        for stat in chosen
                    ],
                }
            ]
            if unmatched := sum(mod.stat_id is None for mod in item.mods):
                notes.append(f"{unmatched} 條詞綴無法對應官方市集，未列入比對")
            if not base_type:
                notes.append("無法確認基底類型，只以詞綴搜尋")
        elif item.rarity in _PLAIN_RARITIES:
            if not base_type:
                raise _NotSearchable("此伺服器的市集查無這個物品名稱")
            if item.rarity == "Gem":
                notes.append("未區分寶石等級與品質")

        if filters:
            query["filters"] = filters
        payload = {"query": query, "sort": {"price": "asc"}}
        if not stats:
            return item, _Query(payload, selected, notes, lead_notes)
        strict = {**payload, "query": {**query, "stats": stats}}
        return item, _Query(strict, selected, notes, lead_notes, fallback=payload)

    async def _roll_conditions(
        self, context: _BatchContext, item: ItemSpec, market: _MarketNames
    ) -> tuple[ItemSpec, list[dict[str, Any]], list[str], list[str]]:
        """（填好 `stat_id` 的物品, 市集詞綴條件, 採用的詞綴, 備註）。

        固定詞綴每件都相同，對價格沒有影響，因此只比對變動詞綴。無法組出條件時回傳空清單，
        由呼叫端以名稱搜尋。
        """
        table = load_unique_rolls()
        # 台服不翻譯名稱，但資料庫以英文名稱為鍵。
        name: str | None = market.name
        if _CJK.search(market.name):
            zh_names = load_zh_names()
            names = zh_names.unique(market.name)
            if len(names) > 1:
                name = table.on_base(names, zh_names.base(item.base_type))
            else:
                name = next(iter(names), None)
        definitions = table.definitions(name) if name else []
        rolled = find_rolled_mods(item.mods, definitions)
        if not rolled:
            if definitions:
                return item, [], [], ["未辨識到變動詞綴，僅以名稱搜尋"]
            return item, [], [], []

        filters: list[RollFilter] = []
        unmatched = 0
        mods = list(item.mods)
        base_type = market.base_type or item.base_type
        try:
            for mod in rolled:
                # 優先採用查詢伺服器的語言，不需要另一個伺服器的詞綴表。
                reading = next(
                    (r for r in mod.readings if _text_realm(r.text) == context.realm),
                    mod.readings[0],
                )
                matcher = await self._matcher(context, _text_realm(reading.text))
                # 模糊比對需掃描上萬條詞綴，移到執行緒避免卡住其他請求。
                match = await asyncio.to_thread(
                    matcher.match,
                    reading.text,
                    mod_type=mod.kind,
                    prefer_local=is_local_mod(base_type, reading.text),
                )
                found = match and to_filter(mod, reading, match)
                if not found:
                    unmatched += 1
                    continue
                filters.append(found)
                if len(mod.indexes) == 1:
                    index = mod.indexes[0]
                    mods[index] = mods[index].model_copy(
                        update={"stat_id": found.stat_ids[0], "value": found.value}
                    )
        except (TradeAPIError, RateLimitedError) as error:
            logger.warning("無法取得詞綴表：%s", _log_reason(error))
            return item, [], [], ["暫時無法取得官方詞綴表，僅以名稱搜尋"]

        item = item.model_copy(update={"mods": mods})
        filters = merge_filters(filters)
        candidates, missing = _requested_rolls(item, filters)
        chosen = select_filters(candidates)
        notes = []
        if chosen:
            shown = "、".join(f"{_label(roll.text)} {roll.describe()}" for roll, _ in chosen)
            notes.append(f"變動詞綴：{shown}")
        if skipped := len(filters) - len(chosen):
            notes.append(f"另有 {skipped} 條變動詞綴未列入條件")
        if missing:
            notes.append(f"{missing} 條指定詞綴不是可比對的變動詞綴")
        if unmatched:
            notes.append(f"{unmatched} 條變動詞綴無法對應官方市集")
        return item, build_stat_groups(chosen), [roll.text for roll, _ in chosen], notes

    # --- 參考資料 ---

    async def _match_mods(
        self, context: _BatchContext, item: ItemSpec
    ) -> tuple[ItemSpec, int]:
        """回傳（填好 `stat_id` 的物品, 因不存在於查詢伺服器而捨棄的指定 `stat_id` 數）。

        兩個伺服器的 stat ID 相同，只有文字不同，因此逐條依語言選擇詞綴表，中英混合也能對應。
        """
        valid = await self._stat_ids(context)
        mods = [
            mod.model_copy(update={"stat_id": None})
            if mod.stat_id and mod.stat_id not in valid
            else mod
            for mod in item.mods
        ]
        rejected = sum(
            before.stat_id != after.stat_id for before, after in zip(item.mods, mods)
        )
        by_realm: dict[Realm, list[int]] = {}
        for index, mod in enumerate(mods):
            by_realm.setdefault(_text_realm(mod.text), []).append(index)
        for realm, indexes in by_realm.items():
            matcher = await self._matcher(context, realm)
            part = item.model_copy(update={"mods": [mods[index] for index in indexes]})
            # 模糊比對需掃描上萬條詞綴，移到執行緒避免卡住其他請求。
            matched = await asyncio.to_thread(matcher.match_item, part)
            for index, mod in zip(indexes, matched):
                mods[index] = mod
        return item.model_copy(update={"mods": mods}), rejected

    async def _stat_ids(self, context: _BatchContext) -> set[str]:
        """查詢的伺服器認得的所有 stat ID；使用其他 ID 會讓市集拒絕整個搜尋。"""

        async def load() -> set[str]:
            return {
                entry["id"]
                for group in await self._trade[context.realm].get_stats()
                for entry in group.get("entries", ())
            }

        return await context.once("stat_ids", load)

    async def _matcher(self, context: _BatchContext, realm: Realm) -> StatMatcher:
        """`realm` 語言的詞綴表；兩邊改版時間不一，因此只保留查詢的伺服器也有的 stat ID。"""

        async def load() -> StatMatcher:
            groups = await self._trade[realm].get_stats()
            if realm != context.realm:
                valid = await self._stat_ids(context)
                groups = [
                    {"entries": [e for e in group.get("entries", ()) if e["id"] in valid]}
                    for group in groups
                ]
            return await asyncio.to_thread(StatMatcher, groups)

        return await context.once(f"stats:{realm}", load)

    async def _known_items(
        self, context: _BatchContext, realm: Realm | None = None
    ) -> tuple[dict[str, tuple[str, set[str]]], dict[str, str]]:
        """（傳奇名稱 → 官方名稱與基底, 基底 → 官方寫法），鍵皆為小寫。"""
        realm = realm or context.realm

        async def load() -> tuple[dict[str, tuple[str, set[str]]], dict[str, str]]:
            names: dict[str, tuple[str, set[str]]] = {}
            types: dict[str, str] = {}
            for group in await self._trade[realm].get_items():
                for entry in group.get("entries", ()):
                    base = entry["type"]
                    types[base.casefold()] = base
                    if name := entry.get("name"):
                        names.setdefault(name.casefold(), (name, set()))[1].add(base)
            return names, types

        return await context.once(f"items:{realm}", load)

    async def _rates(self, context: _BatchContext) -> dict[str, float]:
        """通貨對崇高石的匯率；取得失敗時為空，估價改採最常見的通貨。"""

        async def load() -> dict[str, float]:
            try:
                return await self._scout.get_currency_rates(context.league)
            except ScoutError as error:
                logger.warning("無法取得匯率：%s", error)
                return {}

        return await context.once("rates", load)

    async def _currency_code(self, context: _BatchContext, item: ItemSpec) -> str | None:
        realm = _text_realm(item.name)

        async def load() -> dict[str, str]:
            try:
                groups = await self._trade[realm].get_static()
            except (TradeAPIError, RateLimitedError) as error:
                logger.warning("無法取得通貨代碼：%s", _log_reason(error))
                return {}
            return {
                entry["text"].casefold(): entry["id"]
                for group in groups
                for entry in group.get("entries", ())
                if entry.get("text")
            }

        codes = await context.once(f"static:{realm}", load)
        return codes.get(item.name.casefold())

    async def _unique_reference(
        self, context: _BatchContext, market: _MarketNames
    ) -> float | None:
        try:
            return await self._scout.get_unique_price(
                context.league, market.name, market.base_type
            )
        except ScoutError as error:
            logger.warning("無法取得傳奇參考價：%s", error)
            return None


def _log_reason(error: TradeAPIError | RateLimitedError) -> str:
    """寫入日誌用的失敗原因：錯誤訊息可能含上游內容，因此只取類型與狀態碼。"""
    status = getattr(error, "status_code", None)
    return f"HTTP {status}" if status else type(error).__name__


def _text_realm(text: str) -> Realm:
    """文字所用語言對應的伺服器資料表。"""
    return "tw" if _CJK.search(text) else "intl"


def _untranslatable(kind: str, name: str) -> str:
    return f"國際服查無此繁中{kind}「{name}」的英文對應，建議改貼英文裝備文字或切換台服查詢"


def _resolve_base(base_type: str, rarity: str, types: dict[str, str]) -> str | None:
    """市集認得的基底寫法。魔法物品的名稱含前後綴，取其中最長的已知基底。"""
    name = base_type.casefold()
    if name in types:
        return types[name]
    if rarity != "Magic":
        return None
    padded = f" {name} "
    found = [
        base for base in types if (base in name if _CJK.search(base) else f" {base} " in padded)
    ]
    return types[max(found, key=len)] if found else None


def _merge_candidates(mods: Sequence[ItemMod]) -> list[dict[str, Any]]:
    """已對應的詞綴；同一 stat 出現多次時數值相加，與市集的比對方式一致。"""
    merged: dict[str, dict[str, Any]] = {}
    for mod in mods:
        if not mod.stat_id:
            continue
        if (seen := merged.get(mod.stat_id)) is None:
            merged[mod.stat_id] = {"id": mod.stat_id, "text": mod.text, "value": mod.value}
        else:
            seen["text"] += f" + {mod.text}"
            if mod.value is not None:
                seen["value"] = (seen["value"] or 0) + mod.value
    return list(merged.values())


def _requested_mods(
    item: ItemSpec, candidates: Sequence[dict[str, Any]]
) -> tuple[list[dict[str, Any]], int]:
    """（呼叫端指定的候選詞綴, 無法對應的指定數量）；先比對原文，再忽略數值與標籤差異。"""
    wanted: set[str] = set()
    missing = 0
    for text in item.selected_mod_texts if isinstance(item, RequestedItemSpec) else ():
        same = [mod for mod in item.mods if mod.text == text] or [
            mod for mod in item.mods if normalize_mod_text(mod.text) == normalize_mod_text(text)
        ]
        found = {mod.stat_id for mod in same if mod.stat_id}
        missing += not found
        wanted |= found
    return [candidate for candidate in candidates if candidate["id"] in wanted], missing


def _requested_rolls(
    item: ItemSpec, filters: list[RollFilter]
) -> tuple[list[RollFilter], int]:
    """（可採用的變動詞綴, 無法採用的指定數量）；沒有可用的指定時採用全部。"""
    requested = item.selected_mod_texts if isinstance(item, RequestedItemSpec) else []
    chosen: set[int] = set()
    missing = 0
    for text in requested:
        same = {i for i, roll in enumerate(filters) if roll.text == text} or {
            i
            for i, roll in enumerate(filters)
            if normalize_mod_text(roll.text) == normalize_mod_text(text)
            and mod_type_of(text) in (None, roll.stat_ids[0].partition(".")[0])
        }
        missing += not same
        chosen |= same
    return [filters[i] for i in sorted(chosen)] or filters, missing


def _label(text: str) -> str:
    """備註用的詞綴簡稱：去除數值與標籤，過長時截短。"""
    label = " ".join(_VALUES.sub(" ", text).split())
    return label if len(label) <= 24 else label[:23] + "…"


def _failed_item(source_label: str, error: str) -> FailedItemSpec:
    return FailedItemSpec(
        source_label=source_label,
        name="",
        base_type="",
        rarity="",
        item_level=None,
        corrupted=False,
        mods=[],
        error=error,
    )


def _with_notes(estimate: PriceEstimate, *notes: str) -> PriceEstimate:
    return estimate.model_copy(update={"note": "；".join(filter(None, (estimate.note, *notes)))})


def _unpriced(item: ItemSpec, status: str, note: str) -> PriceEstimate:
    return build_estimate(item, [], trade_url="").model_copy(
        update={"status": status, "note": note}
    )


def _reference_estimate(
    item: ItemSpec,
    price_in_exalted: float,
    rates: dict[str, float],
    reason: str = "",
    trade_url: str = "",
) -> PriceEstimate:
    """以 poe2scout 單一參考價估價；`sample_count` 為 0，因為沒有實際掛單樣本。"""
    listing = Listing("", price_in_exalted, "exalted", "", "", item.name, item.base_type)
    estimate = build_estimate(
        item, [listing], trade_url=trade_url, rates={"exalted": 1.0, **rates}
    )
    return estimate.model_copy(
        update={
            "status": "reference",
            "sample_count": 0,
            "note": "；".join(filter(None, (reason, "採用 poe2scout 國際服參考價，非即時掛單"))),
        }
    )
