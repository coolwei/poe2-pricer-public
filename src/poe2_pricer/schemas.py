"""各模組共用的資料合約。"""

from pydantic import BaseModel


class ItemMod(BaseModel):
    text: str
    value: float | None
    stat_id: str | None = None
    # 進階複製格式自帶的 Roll 區間，例如 `+52(40-60) to maximum Life` 為 `(40-60) to maximum Life`
    roll_text: str | None = None


class ItemSpec(BaseModel):
    source_label: str
    name: str
    base_type: str
    rarity: str
    item_level: int | None
    corrupted: bool
    mods: list[ItemMod]


class PriceEstimate(BaseModel):
    item: ItemSpec
    currency: str
    p25: float | None
    p75: float | None
    quick_sell: float | None
    ideal_price: float | None
    sample_count: int
    filtered_outliers: int
    selected_mods: list[str]
    trade_url: str
    note: str
    status: str


class AppraisalBatch(BaseModel):
    batch_id: str
    created_at_tw: str
    realm: str
    league: str
    results: list[PriceEstimate]
