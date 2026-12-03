"""分批与限流测试：split_into_batches / plan_batches / RateLimiter。"""

import time

from src.models.enums import SendMode
from src.service.queue_service import RateLimiter, plan_batches, split_into_batches


def _rows(n):
    return [{"id": i + 1, "email": f"u{i}@example.com"} for i in range(n)]


# ---------------- split_into_batches ----------------
def test_split_even():
    assert split_into_batches(list(range(6)), 2) == [[0, 1], [2, 3], [4, 5]]


def test_split_uneven_remainder():
    assert split_into_batches(list(range(5)), 2) == [[0, 1], [2, 3], [4]]


def test_split_batch_larger_than_list():
    assert split_into_batches([1, 2], 10) == [[1, 2]]


def test_split_invalid_size_treated_as_one():
    assert split_into_batches([1, 2, 3], 0) == [[1], [2], [3]]
    assert split_into_batches([1, 2, 3], -5) == [[1], [2], [3]]


def test_split_empty():
    assert split_into_batches([], 3) == []


def test_split_preserves_order_and_all_items():
    items = list(range(37))
    out = split_into_batches(items, 7)
    assert [x for b in out for x in b] == items
    assert [len(b) for b in out] == [7, 7, 7, 7, 7, 2]


# ---------------- plan_batches ----------------
def test_plan_individual_batches_by_batch_size():
    batches = plan_batches(_rows(45), SendMode.INDIVIDUAL, batch_size=20, max_per_mail=50)
    assert [len(b) for b in batches] == [20, 20, 5]


def test_plan_bcc_caps_recipients_per_mail():
    # BCC：每封最多 max_per_mail 人，且不超过 batch_size
    batches = plan_batches(_rows(120), SendMode.BCC, batch_size=50, max_per_mail=30)
    assert [len(b) for b in batches] == [30, 30, 30, 30]
    batches = plan_batches(_rows(10), SendMode.BCC, batch_size=4, max_per_mail=30)
    assert [len(b) for b in batches] == [4, 4, 2]


def test_plan_empty():
    assert plan_batches([], SendMode.INDIVIDUAL, 20, 50) == []


def test_plan_no_recipient_lost():
    rows = _rows(23)
    for mode in SendMode:
        batches = plan_batches(rows, mode, batch_size=5, max_per_mail=7)
        assert sorted(r["id"] for b in batches for r in b) == list(range(1, 24))


# ---------------- RateLimiter ----------------
def test_rate_limiter_burst_within_capacity_does_not_wait():
    rl = RateLimiter(per_minute=600)  # 容量 600，每秒 10 个
    t0 = time.monotonic()
    for _ in range(50):
        rl.acquire(1)
    assert time.monotonic() - t0 < 0.2


def test_rate_limiter_blocks_when_exhausted():
    rl = RateLimiter(per_minute=120)  # 容量 120 → 2 个/秒
    rl.acquire(120)                    # 一次性耗尽
    t0 = time.monotonic()
    waited = rl.acquire(2)             # 需要 2 个令牌 ≈ 1 秒
    elapsed = time.monotonic() - t0
    assert waited >= 0.8 and elapsed >= 0.8


def test_rate_limiter_clamps_oversized_request():
    rl = RateLimiter(per_minute=60)
    t0 = time.monotonic()
    rl.acquire(100_000)                # 超过容量按容量处理，不会死等
    assert time.monotonic() - t0 < 0.5
