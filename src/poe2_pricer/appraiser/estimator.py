"""由市集報價估算價格區間。"""

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from math import isfinite
from statistics import median

from poe2_pricer.schemas import ItemSpec, PriceEstimate
from poe2_pricer.trade.trade2_client import Listing

OUTLIER_PERCENT = 15
MIN_SAMPLES_TO_TRIM = 3  # 少於此數時剔除一筆就會失去代表性
LOW_CONFIDENCE_SAMPLES = 5
QUICK_SELL_RATIO = 0.95


@dataclass(frozen=True)
class PriceStats:
    """`sample_count` 為剔除後實際用於計算的筆數。"""

    p25: float | None
    p75: float | None
    quick_sell: float | None
    ideal_price: float | None
    sample_count: int
    filtered_outliers: int


def _percentile(ordered: Sequence[float], fraction: float) -> float:
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def _round(value: float) -> float:
    return round(value, 2) if value >= 1 else float(f"{value:.3g}")


def estimate_prices(prices: Sequence[float]) -> PriceStats:
    """剔除最低 15%（無條件進位）後計算價格區間。

    速賣價為 P25 的 95 折，但不低於剔除後的最低價；理想價為中位數。
    """
    ordered = sorted(price for price in prices if isfinite(price) and price > 0)
    count = len(ordered)
    trimmed = -(-count * OUTLIER_PERCENT // 100) if count >= MIN_SAMPLES_TO_TRIM else 0
    kept = ordered[trimmed:]
    if not kept:
        return PriceStats(None, None, None, None, 0, 0)
    p25 = _percentile(kept, 0.25)
    return PriceStats(
        p25=_round(p25),
        p75=_round(_percentile(kept, 0.75)),
        quick_sell=_round(max(kept[0], p25 * QUICK_SELL_RATIO)),
        ideal_price=_round(median(kept)),
        sample_count=len(kept),
        filtered_outliers=trimmed,
    )


def _to_common_currency(
    listings: Sequence[Listing], rates: Mapping[str, float]
) -> tuple[str, list[float]]:
    """將報價換算成同一種通貨；沒有匯率時只採用最常見的通貨。"""
    in_exalted = [
        listing.amount * rates[listing.currency]
        for listing in listings
        if rates.get(listing.currency)
    ]
    if in_exalted:
        divine = rates.get("divine")
        if divine and median(in_exalted) >= divine:
            return "divine", [price / divine for price in in_exalted]
        return "exalted", in_exalted
    if not listings:
        return "exalted", []
    currency = Counter(listing.currency for listing in listings).most_common(1)[0][0]
    return currency, [l.amount for l in listings if l.currency == currency]


def build_estimate(
    item: ItemSpec,
    listings: Sequence[Listing],
    *,
    trade_url: str,
    selected_mods: Sequence[str] = (),
    rates: Mapping[str, float] | None = None,
) -> PriceEstimate:
    """`rates` 為通貨對崇高石的匯率，見 `ScoutClient.get_currency_rates()`。

    `status` 為 `ok`、`low_confidence`（樣本不足）或 `no_data`。
    """
    currency, prices = _to_common_currency(listings, rates or {})
    stats = estimate_prices(prices)

    notes = []
    if stats.sample_count == 0:
        status = "no_data"
        notes.append("查無可用報價")
    elif stats.sample_count < LOW_CONFIDENCE_SAMPLES:
        status = "low_confidence"
        notes.append(f"僅 {stats.sample_count} 筆有效報價，僅供參考")
    else:
        status = "ok"
    if stats.filtered_outliers:
        notes.append(f"已剔除最低 {OUTLIER_PERCENT}% 報價共 {stats.filtered_outliers} 筆")
    if skipped := len(listings) - len(prices):
        notes.append(f"{skipped} 筆報價因缺少匯率未計入")

    return PriceEstimate(
        item=item,
        currency=currency,
        p25=stats.p25,
        p75=stats.p75,
        quick_sell=stats.quick_sell,
        ideal_price=stats.ideal_price,
        sample_count=stats.sample_count,
        filtered_outliers=stats.filtered_outliers,
        selected_mods=list(selected_mods),
        trade_url=trade_url,
        note="；".join(notes),
        status=status,
    )
