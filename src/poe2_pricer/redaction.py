"""遮蔽外部內容中回顯的登入憑證與 API Key。"""

import logging
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import quote, quote_plus, unquote

MASK = "***"

_SESSION_PATTERN = re.compile(
    r"""(POESESSID)["'\\]*\s*(?:=|:|%(?:25)*3D)\s*["'\\]*[^\s;,"'\\&<>]+""", re.IGNORECASE
)


def _encoded_forms(secret: str) -> set[str]:
    """原值與 URL 編碼形式；含重複編碼，因為上游回傳的值會再被組進網址。"""
    forms = {secret}
    for _ in range(2):
        forms |= {
            encoded
            for form in forms
            for encoded in (quote(form), quote(form, safe=""), quote_plus(form))
        }
    return forms


class Redactor:
    """可直接呼叫；遞迴處理字串、串列與字典，其他型別原樣回傳。"""

    def __init__(self, secrets: Iterable[str]) -> None:
        forms = {form for secret in secrets if secret for form in _encoded_forms(secret)}
        # 長的優先，避免較短的形式先命中而殘留片段；不分大小寫以涵蓋 %2f 與 %2F。
        ordered = sorted(forms, key=len, reverse=True)
        self._secrets = re.compile("|".join(map(re.escape, ordered)), re.IGNORECASE)
        self._enabled = bool(ordered)

    def contains_secret(self, value: Any) -> bool:
        """是否含有已設定的憑證（原值或 URL 編碼形式）；遞迴檢查字串、串列與字典。"""
        if not self._enabled:
            return False
        if isinstance(value, str):
            # 逐層解碼，涵蓋只編碼部分字元等 `_encoded_forms` 未列舉的寫法。
            for _ in range(3):
                if self._secrets.search(value):
                    return True
                value = unquote(value)
            return False
        if isinstance(value, list | tuple):
            return any(self.contains_secret(item) for item in value)
        if isinstance(value, dict):
            return any(self.contains_secret(item) for pair in value.items() for item in pair)
        return False

    def __call__(self, value: Any) -> Any:
        if isinstance(value, str):
            if self._enabled:
                value = self._secrets.sub(MASK, value)
            return _SESSION_PATTERN.sub(rf"\1={MASK}", value)
        if isinstance(value, list | tuple):
            return [self(item) for item in value]
        if isinstance(value, dict):
            return {self(key): self(item) for key, item in value.items()}
        return value


class _RedactingFilter(logging.Filter):
    """遮蔽日誌的訊息與參數；參數的數量與非字串型別不變，uvicorn 的格式化器才能解讀。"""

    def __init__(self, redact: Redactor) -> None:
        super().__init__()
        self._redact = redact

    def _clean(self, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        value = self._redact(value)
        # 只編碼部分字元等無法精確定位的寫法，整段遮蔽。
        return MASK if self._redact.contains_secret(value) else value

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._clean(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(map(self._clean, record.args))
        return True


@contextmanager
def redacted_server_logs(redact: Redactor) -> Iterator[None]:
    """期間內遮蔽 uvicorn 日誌中的憑證；網址的查詢字串由使用者輸入，可能含誤填的憑證。

    `uvicorn.error` 也會記錄 WebSocket 連線的網址，且不受 `--no-access-log` 影響。
    """
    log_filter = _RedactingFilter(redact)
    loggers = [logging.getLogger(name) for name in ("uvicorn.access", "uvicorn.error")]
    for logger in loggers:
        logger.addFilter(log_filter)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeFilter(log_filter)
