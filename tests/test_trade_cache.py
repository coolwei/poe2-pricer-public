import pytest

from poe2_pricer.schemas import AppraisalBatch
from poe2_pricer.trade.cache import SQLiteStore


class Clock:
    now = 1_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    return SQLiteStore(tmp_path / "nested" / "dir" / "test.db", clock=clock)


def batch(batch_id, created_at_tw):
    return AppraisalBatch(
        batch_id=batch_id,
        created_at_tw=created_at_tw,
        realm="tw",
        league="標準模式",
        results=[],
    )


@pytest.mark.parametrize(
    ("kind", "ttl"),
    [("leagues", 86400), ("stats", 86400), ("poe2scout", 300), ("trade2", 300)],
)
def test_cache_expires_after_ttl(store, clock, kind, ttl):
    store.set(kind, "key", {"名稱": [1, 2]})
    clock.now += ttl - 1
    assert store.get(kind, "key") == {"名稱": [1, 2]}
    clock.now += 1
    assert store.get(kind, "key") is None


def test_cache_kinds_do_not_collide_and_persist(store, clock, tmp_path):
    store.set("leagues", "intl", ["a"])
    store.set("stats", "intl", ["b"])
    reopened = SQLiteStore(tmp_path / "nested" / "dir" / "test.db", clock=clock)
    assert reopened.get("leagues", "intl") == ["a"]
    assert reopened.get("stats", "intl") == ["b"]


def test_history_lists_newest_first(store):
    store.save_batch(batch("middle", "2026-01-02T00:00:00+08:00"))
    store.save_batch(batch("newest", "2026-01-02T01:00:00+00:00"))  # 台灣時間 09:00
    store.save_batch(batch("oldest", "2026-01-01 23:00:00"))
    history = store.list_history()
    assert [b.batch_id for b in history] == ["newest", "middle", "oldest"]
    assert history[0].created_at_tw == "2026-01-02T09:00:00+08:00"
    assert [b.batch_id for b in store.list_history(limit=1, offset=1)] == ["middle"]


def test_history_same_timestamp_uses_insertion_order(store):
    for name in ("first", "second"):
        store.save_batch(batch(name, "2026-01-01T00:00:00+08:00"))
    assert [b.batch_id for b in store.list_history()] == ["second", "first"]


def test_blank_timestamp_is_filled_with_gmt8(store):
    assert store.save_batch(batch("x", "")).created_at_tw.endswith("+08:00")


def test_saving_same_batch_replaces_it(store):
    store.save_batch(batch("x", "2026-01-01T00:00:00+08:00"))
    store.save_batch(batch("x", "2026-01-03T00:00:00+08:00"))
    assert [b.created_at_tw for b in store.list_history()] == ["2026-01-03T00:00:00+08:00"]


def test_delete_batch_and_clear_history(store):
    for name in ("a", "b", "c"):
        store.save_batch(batch(name, "2026-01-01T00:00:00+08:00"))
    store.set("stats", "tw", [1])
    assert store.delete_batch("b") is True
    assert store.delete_batch("b") is False
    assert [b.batch_id for b in store.list_history()] == ["c", "a"]
    assert store.clear_history() == 2
    assert store.list_history() == []
    assert store.get("stats", "tw") == [1]
