"""SQLite 持久化層：外部 API 快取與估價歷史紀錄。"""

import hashlib
import json
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from poe2_pricer.schemas import AppraisalBatch

TAIPEI = timezone(timedelta(hours=8))

CacheKind = Literal["leagues", "stats", "items", "static", "poe2scout", "trade2"]
CACHE_TTL_SECONDS: dict[str, int] = {
    "leagues": 24 * 3600,
    "stats": 24 * 3600,
    "items": 24 * 3600,
    "static": 24 * 3600,
    "poe2scout": 5 * 60,
    "trade2": 5 * 60,
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cache (
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    payload TEXT NOT NULL,
    expires_at REAL NOT NULL,
    PRIMARY KEY (kind, key)
);
CREATE TABLE IF NOT EXISTS appraisal_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL UNIQUE,
    created_at_tw TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_history_created
    ON appraisal_history (created_at_tw DESC, id DESC);
"""


def now_tw() -> str:
    """GMT+8 的 ISO 8601 時間戳。"""
    return datetime.now(TAIPEI).isoformat(timespec="seconds")


def _normalize_tw(value: str) -> str:
    """統一成 GMT+8 固定格式，讓字串排序等同時間排序；無時區者視為 GMT+8。"""
    if not value:
        return now_tw()
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=TAIPEI)
    return moment.astimezone(TAIPEI).isoformat(timespec="seconds")


def _hash_key(key: str) -> str:
    """快取鍵可能含使用者輸入（例如誤填在聯盟欄位的金鑰），因此只存雜湊值。"""
    return hashlib.sha256(key.encode()).hexdigest()


class SQLiteStore:
    """每次操作使用獨立連線，因此可跨執行緒共用同一個實例。

    `redact` 會套用在所有寫入的內容上，確保憑證不會被持久化；讀取歷史時再套用一次，
    以涵蓋舊版寫入的紀錄。
    """

    def __init__(
        self,
        db_path: Path | str,
        *,
        clock: Callable[[], float] = time.time,
        redact: Callable[[Any], Any] = lambda value: value,
    ) -> None:
        self._path = Path(db_path)
        self._clock = clock
        self._redact = redact
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self._path)
        try:
            with db:
                yield db
        finally:
            db.close()

    # --- 快取 ---

    def get(self, kind: CacheKind, key: str) -> Any | None:
        """取得未過期的快取；不存在或過期時回傳 None。"""
        with self._connect() as db:
            row = db.execute(
                "SELECT payload FROM cache WHERE kind = ? AND key = ? AND expires_at > ?",
                (kind, _hash_key(key), self._clock()),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def set(self, kind: CacheKind, key: str, value: Any) -> None:
        """寫入快取，並順便清掉所有已過期的項目。"""
        now = self._clock()
        payload = json.dumps(self._redact(value), ensure_ascii=False)
        with self._connect() as db:
            db.execute("DELETE FROM cache WHERE expires_at <= ?", (now,))
            db.execute(
                "INSERT OR REPLACE INTO cache VALUES (?, ?, ?, ?)",
                (kind, _hash_key(key), payload, now + CACHE_TTL_SECONDS[kind]),
            )

    # --- 歷史紀錄 ---

    def save_batch(self, batch: AppraisalBatch) -> AppraisalBatch:
        """儲存估價批次（同 batch_id 覆寫），回傳實際寫入（已遮蔽憑證、時間戳正規化）的內容。"""
        saved = AppraisalBatch.model_validate(self._redact(batch.model_dump()))
        saved.created_at_tw = _normalize_tw(batch.created_at_tw)
        with self._connect() as db:
            db.execute(
                "INSERT INTO appraisal_history (batch_id, created_at_tw, payload)"
                " VALUES (?, ?, ?) ON CONFLICT (batch_id) DO UPDATE SET"
                " created_at_tw = excluded.created_at_tw, payload = excluded.payload",
                (saved.batch_id, saved.created_at_tw, saved.model_dump_json()),
            )
        return saved

    def list_history(self, limit: int = 50, offset: int = 0) -> list[AppraisalBatch]:
        """最新的排在最前面。"""
        with self._connect() as db:
            rows = db.execute(
                "SELECT payload FROM appraisal_history"
                " ORDER BY created_at_tw DESC, id DESC LIMIT ? OFFSET ?",
                (max(0, limit), max(0, offset)),
            ).fetchall()
        return [AppraisalBatch.model_validate(self._redact(json.loads(row[0]))) for row in rows]

    def delete_batch(self, batch_id: str) -> bool:
        """刪除單筆；回傳是否確實有刪到。"""
        with self._connect() as db:
            cursor = db.execute(
                "DELETE FROM appraisal_history WHERE batch_id = ?", (batch_id,)
            )
        return cursor.rowcount > 0

    def clear_history(self) -> int:
        """刪除全部歷史紀錄（不影響快取），回傳刪除筆數。"""
        with self._connect() as db:
            return db.execute("DELETE FROM appraisal_history").rowcount
