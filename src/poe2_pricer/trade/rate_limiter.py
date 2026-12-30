"""依 GGG 回應標頭運作的非同步滑動視窗限流器。"""

import asyncio
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

# 尚未收到標頭前採用的額度（hits, period, penalty），取自官方目前的公開限制。
DEFAULT_LIMITS: dict[str, tuple[tuple[int, int, int], ...]] = {
    "search": ((5, 10, 60), (15, 60, 300), (30, 300, 1800)),
    "fetch": ((12, 4, 10), (16, 12, 300), (50, 300, 300)),
}
FALLBACK_LIMITS = ((5, 10, 60),)
DEFAULT_429_COOLDOWN = 60.0


class RateLimitedError(Exception):
    """需要等待的時間超過上限，或多次重試後仍被限流。"""

    def __init__(self, policy: str, retry_after: float) -> None:
        super().__init__(f"{policy} 已被限流，請於 {math.ceil(retry_after)} 秒後再試")
        self.policy = policy
        self.retry_after = retry_after


@dataclass
class _Window:
    rule: str
    max_hits: int
    period: int
    penalty: int
    hits: deque[float] = field(default_factory=deque)

    def prune(self, now: float) -> None:
        while self.hits and self.hits[0] + self.period <= now:
            self.hits.popleft()

    def wait_time(self, now: float, margin: int) -> float:
        self.prune(now)
        usable = max(1, self.max_hits - margin)
        excess = len(self.hits) - usable
        return self.hits[excess] + self.period - now if excess >= 0 else 0.0


@dataclass
class _Policy:
    windows: dict[tuple[str, int], _Window]
    cooldown_until: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _parse_triples(value: str) -> list[tuple[int, int, int]]:
    """解析 `a:b:c,a:b:c`；忽略格式不符的片段。"""
    triples = []
    for part in value.split(","):
        try:
            first, second, third = (int(number) for number in part.split(":"))
        except ValueError:
            continue
        triples.append((first, second, third))
    return triples


def _parse_retry_after(value: str | None) -> float | None:
    """`Retry-After` 可為秒數或 HTTP 日期。"""
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            moment = parsedate_to_datetime(value)
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        seconds = (moment - datetime.now(UTC)).total_seconds()
    return max(0.0, seconds) if math.isfinite(seconds) else None


class RateLimiter:
    """每個 policy（例如 `intl:search`）各自維護多條規則的滑動視窗。

    `safety_margin` 是每條規則保留不用的次數；`max_wait` 是單次請求願意等待的
    秒數，超過即拋出 `RateLimitedError`，避免前端請求卡住數十分鐘。
    """

    def __init__(
        self,
        *,
        safety_margin: int = 1,
        max_wait: float = 120.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._margin = safety_margin
        self._max_wait = max_wait
        self._clock = clock
        self._sleep = sleep
        self._policies: dict[str, _Policy] = {}

    def _policy(self, name: str) -> _Policy:
        if name not in self._policies:
            limits = DEFAULT_LIMITS.get(name.rpartition(":")[2], FALLBACK_LIMITS)
            self._policies[name] = _Policy(
                {
                    ("default", period): _Window("default", hits, period, penalty)
                    for hits, period, penalty in limits
                }
            )
        return self._policies[name]

    def _wait_time(self, policy: _Policy, now: float) -> float:
        waits = [w.wait_time(now, self._margin) for w in policy.windows.values()]
        return max(0.0, policy.cooldown_until - now, *waits)

    async def acquire(self, name: str) -> float:
        """必要時等待，取得一次請求額度；回傳實際等待的秒數。"""
        policy = self._policy(name)
        waited = 0.0
        async with policy.lock:
            while (wait := self._wait_time(policy, self._clock())) > 0:
                if waited + wait > self._max_wait:
                    raise RateLimitedError(name, wait)
                await (self._sleep or asyncio.sleep)(wait)
                waited += wait
            now = self._clock()
            for window in policy.windows.values():
                window.hits.append(now)
        return waited

    def update(self, name: str, headers: Mapping[str, str], status_code: int = 200) -> None:
        """以回應標頭校正規則、已用次數與冷卻時間。"""
        policy = self._policy(name)
        now = self._clock()
        lowered = {key.lower(): value for key, value in headers.items()}
        restricted = 0

        rules = [r.strip() for r in lowered.get("x-rate-limit-rules", "").split(",")]
        windows: dict[tuple[str, int], _Window] = {}
        for rule in filter(None, rules):
            prefix = f"x-rate-limit-{rule.lower()}"
            states = {
                period: (hits, remaining)
                for hits, period, remaining in _parse_triples(
                    lowered.get(f"{prefix}-state", "")
                )
            }
            for max_hits, period, penalty in _parse_triples(lowered.get(prefix, "")):
                previous = policy.windows.get((rule, period)) or policy.windows.get(
                    ("default", period)
                )
                window = _Window(rule, max_hits, period, penalty)
                if previous:
                    window.hits.extend(previous.hits)
                window.prune(now)
                hits, remaining = states.get(period, (0, 0))
                # 伺服器計數較高（例如瀏覽器共用同一 IP）時補足差額。
                window.hits.extend([now] * (hits - len(window.hits)))
                restricted = max(restricted, remaining)
                windows[rule, period] = window
        if windows:
            policy.windows = windows

        retry_after = _parse_retry_after(lowered.get("retry-after"))
        if status_code == 429:
            cooldown = max(retry_after or 0.0, restricted) or DEFAULT_429_COOLDOWN
        else:
            cooldown = max(retry_after or 0.0, restricted)
        if cooldown > 0:
            policy.cooldown_until = max(policy.cooldown_until, now + cooldown)

    def get_status(self) -> dict:
        """目前限流狀態，可直接序列化為 JSON 供前端顯示。"""
        now = self._clock()
        policies = {}
        for name, policy in self._policies.items():
            rules = []
            for window in policy.windows.values():
                window.prune(now)
                used = len(window.hits)
                rules.append(
                    {
                        "rule": window.rule,
                        "max_hits": window.max_hits,
                        "period": window.period,
                        "penalty": window.penalty,
                        "used": used,
                        "remaining": max(0, window.max_hits - used),
                    }
                )
            cooldown = max(0.0, policy.cooldown_until - now)
            policies[name] = {
                "in_cooldown": cooldown > 0,
                "cooldown_seconds": round(cooldown, 1),
                "next_request_in": round(self._wait_time(policy, now), 1),
                "rules": rules,
            }
        return {
            "limited": any(p["next_request_in"] > 0 for p in policies.values()),
            "policies": policies,
        }
