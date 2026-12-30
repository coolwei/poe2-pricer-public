"""MCP Server：供 Agent 以極少的 token 查價，全程不呼叫 New API。

`poe2-pricer-mcp` 預設以 stdio 執行；網頁服務則將同一組工具掛在 `/mcp`。
工具說明與回傳內容都會佔用 Agent 的 context，新增欄位前請先評估必要性。
"""

import argparse
import asyncio
import inspect
import json
import logging
import traceback
from typing import Any, get_args

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.tools import Tool
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from poe2_pricer.appraiser.service import (
    AppraisalService,
    Realm,
    RequestedItemSpec,
    SecretInputError,
)
from poe2_pricer.config import Settings, get_settings
from poe2_pricer.llm.new_api_client import MAX_KEY_MODS
from poe2_pricer.parser.text_parser import (
    MAX_ITEMS,
    TextLimitError,
    normalize_rarity,
    parse_items,
    parse_mod,
)
from poe2_pricer.schemas import AppraisalBatch, PriceEstimate
from poe2_pricer.trade.rate_limiter import RateLimitedError
from poe2_pricer.trade.trade2_client import TradeAPIError

logger = logging.getLogger(__name__)

MAX_TEXT_CHARS = 50_000
MAX_LEAGUE_CHARS = 100
MAX_KEYWORD_CHARS = 100
MAX_STATS = 25
MAX_RESPONSE_CHARS = 1200  # 清單類工具序列化後的總長必須小於此值

# 加上約 104 字元的批次外框後，單件回傳仍低於 1,200 字元。
MAX_ESTIMATE_CHARS = 1080

_NUMBER_FIELDS = {
    "p25", "p75", "quick_sell", "ideal_price", "sample_count", "filtered_outliers",
}  # fmt: skip


class _InputError(Exception):
    """參數不符要求；訊息可直接回傳給 Agent。"""


_SAFE_ERRORS = (
    ToolError, _InputError, TextLimitError, SecretInputError, RateLimitedError, TradeAPIError,
)  # fmt: skip


class _ModInput(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    text: str = Field(min_length=1, max_length=300)
    value: float | None = None
    stat_id: str | None = Field(default=None, pattern=r"^[a-z]+\.[\w|.]+$", max_length=100)


class _ItemInput(BaseModel):
    source_label: str = Field(default="", max_length=100)
    name: str = Field(default="", max_length=200)
    base_type: str = Field(default="", max_length=200)
    rarity: str = Field(max_length=20)
    item_level: int | None = None
    corrupted: bool = False
    mods: list[_ModInput] = Field(default=[], max_length=30)
    selected_mod_texts: list[str] = Field(default=[], max_length=MAX_KEY_MODS)

    @field_validator("mods", mode="before")
    @classmethod
    def _accept_plain_text(cls, mods: Any) -> Any:
        if not isinstance(mods, list):
            return mods
        return [{"text": mod} if isinstance(mod, str) else mod for mod in mods]


class _CompactServer(FastMCP):
    """工具失敗時只回傳安全的訊息；預設行為會附上例外原文與輸入值。"""

    def __init__(self, service: AppraisalService, **options: Any) -> None:
        super().__init__(**options)
        self._redact = service.redact

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        try:
            return await super().call_tool(name, arguments)
        except ToolError as error:
            message = _describe_error(error.__cause__ or error)
        raise ToolError(self._redact(message))

    async def run_streamable_http_async(self) -> None:
        """與上游相同，但停用存取日誌：完整網址可能含誤填的憑證。"""
        config = uvicorn.Config(
            self.streamable_http_app(),
            host=self.settings.host,
            port=self.settings.port,
            log_level=self.settings.log_level.lower(),
            access_log=False,
        )
        await uvicorn.Server(config).serve()


def _describe_error(error: BaseException) -> str:
    if isinstance(error, ValidationError):
        return _describe_validation(error)
    if isinstance(error, _SAFE_ERRORS):
        return str(error)
    # 例外訊息可能含外部內容，只記錄類型與程式位置。
    logger.error(
        "MCP 工具發生未預期錯誤：%s\n%s",
        type(error).__name__,
        "".join(traceback.format_tb(error.__traceback__)),
    )
    return "伺服器內部錯誤"


def _describe_validation(error: ValidationError, prefix: str = "") -> str:
    """列出前幾個錯誤的位置與原因，不含輸入值。"""
    return "；".join(
        f"{'.'.join(filter(None, (prefix, *map(str, detail['loc']))))}: {detail['msg']}"
        for detail in error.errors(include_input=False, include_url=False)[:3]
    )


def _build_item(entry: dict[str, Any], index: int) -> RequestedItemSpec:
    try:
        parsed = _ItemInput.model_validate(entry)
    except ValidationError as error:
        raise _InputError(_describe_validation(error, f"items.{index - 1}")) from None
    name, base_type = parsed.name.strip(), parsed.base_type.strip()
    if not (name or base_type):
        raise _InputError(f"items.{index - 1}: name 與 base_type 至少需要一個")
    rarity = normalize_rarity(parsed.rarity)
    mods = []
    for mod in parsed.mods:
        # 數值以詞綴文字為準，與文字貼上的結果一致。
        item_mod = parse_mod(mod.text)
        if item_mod.value is None:
            item_mod.value = mod.value
        item_mod.stat_id = mod.stat_id
        mods.append(item_mod)
    return RequestedItemSpec(
        source_label=parsed.source_label.strip() or f"物品 #{index}",
        name=name or base_type,
        # 只有稀有與傳奇物品的名稱和基底不同。
        base_type=base_type or ("" if rarity in {"Rare", "Unique"} else name),
        rarity=rarity,
        item_level=parsed.item_level,
        corrupted=parsed.corrupted,
        mods=mods,
        selected_mod_texts=[
            parse_mod(text).text for text in parsed.selected_mod_texts if text.strip()
        ],
    )


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _to_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _bounded_json(result: dict[str, Any], key: str) -> str:
    """序列化結果；過長時由 `result[key]` 的尾端逐筆捨棄，並標記 `truncated`。"""
    entries = list(result[key])
    text = _to_json(result)
    while len(text) >= MAX_RESPONSE_CHARS and entries:
        entries.pop()
        text = _to_json({**result, key: entries, "truncated": True})
    return text


def _compact_estimate(estimate: PriceEstimate) -> dict[str, Any]:
    """將單件結果壓到 `MAX_ESTIMATE_CHARS` 以內；完整內容保留在歷史紀錄。

    傳入的內容必須已遮蔽憑證，否則截短後殘留的片段將無法辨識。網址截短就會失效，
    因此先縮短其他文字，仍然超過時才整個省略網址。
    """
    for trade_url in (estimate.trade_url, ""):
        omitted = "市集網址過長已省略；" if estimate.trade_url and not trade_url else ""
        for divisor in (1, 2, 4, 8):
            result = {
                "source_label": _shorten(estimate.item.source_label, 40 // divisor),
                "name": _shorten(estimate.item.name, 60 // divisor),
                "currency": _shorten(estimate.currency, 40 // divisor),
                **estimate.model_dump(include=_NUMBER_FIELDS),
                "selected_mods": [
                    _shorten(text, 60 // divisor)
                    for text in estimate.selected_mods[:MAX_KEY_MODS]
                ],
                "trade_url": trade_url,
                "note": omitted + _shorten(estimate.note, 120 // divisor),
                "status": estimate.status,
            }
            if len(_to_json(result)) <= MAX_ESTIMATE_CHARS:
                return result
    return result


def _batch_json(batch: AppraisalBatch) -> str:
    return _to_json(
        {
            "batch_id": batch.batch_id,
            "created_at_tw": batch.created_at_tw,
            "results": [_compact_estimate(estimate) for estimate in batch.results],
        }
    )


def _parse_realm(realm: str) -> Realm | None:
    realm = realm.strip().lower()
    if realm and realm not in get_args(Realm):
        raise _InputError("realm 只能是 intl 或 tw")
    return realm or None  # type: ignore[return-value]


def _slim_tool(function: Any) -> Tool:
    """關閉 outputSchema（避免結果重複輸出兩份），並移除 schema 中無用的 title。"""
    tool = Tool.from_function(
        function, description=inspect.getdoc(function), structured_output=False
    )
    tool.parameters.pop("title", None)
    for schema in tool.parameters["properties"].values():
        schema.pop("title", None)
    return tool


def _transport_security(bind_host: str) -> TransportSecuritySettings:
    """只接受以綁定位址或本機連線的請求，防止惡意網頁以 DNS rebinding 存取。"""
    hosts = [f"[{bind_host}]" if ":" in bind_host else bind_host, "127.0.0.1", "localhost", "[::1]"]
    return TransportSecuritySettings(
        allowed_hosts=[pattern for host in hosts for pattern in (host, f"{host}:*")],
        allowed_origins=[
            pattern for host in hosts for pattern in (f"http://{host}", f"http://{host}:*")
        ],
    )


def create_server(service: AppraisalService, settings: Settings) -> FastMCP:
    """建立共用 `service` 的 MCP Server；`service` 的生命週期由呼叫端負責。"""

    def target(realm: str, league: str) -> tuple[Realm, str]:
        league = league.strip()
        if len(league) > MAX_LEAGUE_CHARS:
            raise _InputError(f"league 不可超過 {MAX_LEAGUE_CHARS} 字元")
        return _parse_realm(realm) or settings.poe2_realm, league or settings.poe2_league

    async def poe2_appraise_text(raw_text: str, realm: str = "", league: str = "") -> str:
        """Price PoE2 item(s) from in-game copied text (EN/繁中). realm: intl|tw."""
        where = target(realm, league)
        if len(raw_text) > MAX_TEXT_CHARS:
            raise _InputError(f"raw_text 不可超過 {MAX_TEXT_CHARS} 字元")
        items = parse_items(raw_text)
        if not items:
            raise _InputError("文字中沒有辨識到裝備，請貼上含 Rarity／稀有度 的完整物品文字")
        return _batch_json(await service.appraise_items(*where, items))

    async def poe2_appraise_structured(
        items: list[dict], realm: str = "", league: str = ""
    ) -> str:
        """Price PoE2 items read from screenshots. Copy text verbatim, don't translate.
        item: {source_label,name,base_type,rarity:Normal|Magic|Rare|Unique|Currency|Gem,
        mods:[str],item_level?,corrupted?,selected_mod_texts?:[≤4 key mods to match]}"""
        where = target(realm, league)
        if not 1 <= len(items) <= MAX_ITEMS:
            raise _InputError(f"items 需要 1 到 {MAX_ITEMS} 件")
        specs = [_build_item(entry, index) for index, entry in enumerate(items, start=1)]
        return _batch_json(await service.appraise_items(*where, specs))

    async def poe2_search_stats(keyword: str, realm: str = "", limit: int = 10) -> str:
        """Fuzzy-search official trade stat_ids by mod text."""
        keyword = keyword.strip()
        if not 1 <= len(keyword) <= MAX_KEYWORD_CHARS:
            raise _InputError(f"keyword 需要 1 到 {MAX_KEYWORD_CHARS} 字元")
        found = await service.search_stats(
            _parse_realm(realm), keyword, min(max(limit, 1), MAX_STATS)
        )
        for stat in found["stats"]:
            stat["text"] = _shorten(stat["text"], 200)
        return _bounded_json(found, "stats")

    async def poe2_get_leagues_and_status(realm: str = "") -> str:
        """List leagues and current rate-limit status."""
        selected = _parse_realm(realm) or settings.poe2_realm
        result: dict[str, Any] = {"realm": selected, "default_league": settings.poe2_league}
        try:
            result["leagues"] = [league["id"] for league in await service.get_leagues(selected)]
        except (TradeAPIError, RateLimitedError) as error:
            # 限流或市集故障時，限流狀態仍有參考價值。
            result |= {"leagues": [], "note": str(error)}
        status = service.rate_limit_status(selected)
        del status["policies"]
        result = service.redact({**result, "rate_limit": status})
        if "note" in result:
            # 必須先遮蔽再截短，否則跨越截斷處的憑證會殘留前段。
            result["note"] = _shorten(result["note"], 160)
        return _bounded_json(result, "leagues")

    return _CompactServer(
        service,
        name="poe2-pricer",
        tools=[
            _slim_tool(function)
            for function in (
                poe2_appraise_text,
                poe2_appraise_structured,
                poe2_search_stats,
                poe2_get_leagues_and_status,
            )
        ],
        host=settings.bind_host,
        port=settings.bind_port,
        # 不保留 session：容器重啟後 Agent 不需重新連線，也沒有閒置 session 要清理。
        stateless_http=True,
        transport_security=_transport_security(settings.bind_host),
        log_level="WARNING",
    )


async def _serve(settings: Settings, transport: str) -> None:
    service = AppraisalService(settings)
    try:
        server = create_server(service, settings)
        if transport == "stdio":
            await server.run_stdio_async()
        else:
            await server.run_streamable_http_async()
    finally:
        await service.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="poe2-pricer-mcp", description="PoE2 鑑價 MCP Server")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="streamable-http 只監聽 BIND_HOST:BIND_PORT，路徑為 /mcp",
    )
    transport = parser.parse_args().transport
    try:
        asyncio.run(_serve(get_settings(), transport))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
