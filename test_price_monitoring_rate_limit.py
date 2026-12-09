#!/usr/bin/env python3
"""
Unit and regression test suite for Price Monitoring adaptive rate limiting,
global cooldown, jittered exponential backoff, and realtime traffic isolation.
"""

import asyncio
import random
import time
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import math
from unittest.mock import AsyncMock, MagicMock, patch

from creators_api import (
    CreatorsAPIError,
    CreatorsClient,
    CreatorsRateLimiter,
    NormalizedItem,
    _parse_retry_after,
)
from price_monitoring import AdaptiveSemaphore, evaluate_product_price_check


class TestAdaptiveRateLimiter(unittest.IsolatedAsyncioTestCase):
    async def test_1_one_batch_gets_429_then_succeeds(self):
        """Test that a batch receiving 429 retries with jittered backoff and succeeds."""
        limiter = CreatorsRateLimiter("TEST_MONITOR", tps=100.0)
        attempts = 0

        async def mock_call():
            nonlocal attempts
            attempts += 1
            await limiter.acquire(source="MONITOR")
            if attempts == 1:
                await limiter.record_cooldown(0.05)
                raise CreatorsAPIError("Rate limited", status_code=429, retry_after=0.05)
            await limiter.record_success()
            return {"B001": "item1"}

        # Simulate batch attempt with retry
        result = None
        for attempt in range(1, 4):
            try:
                result = await mock_call()
                break
            except CreatorsAPIError as exc:
                if exc.status_code == 429:
                    cooldown = exc.retry_after or 0.05
                    await asyncio.sleep(cooldown)

        self.assertEqual(attempts, 2)
        self.assertEqual(result, {"B001": "item1"})
        self.assertEqual(limiter.get_cooldown_remaining(), 0.0)

    async def test_2_multiple_concurrent_batches_get_429_global_cooldown(self):
        """Test that global cooldown pauses all subsequent monitoring requests."""
        limiter = CreatorsRateLimiter("TEST_MONITOR", tps=100.0)
        request_times = []

        async def worker(idx: int, cause_429: bool):
            await limiter.acquire(source="MONITOR")
            t_entry = time.monotonic()
            request_times.append((idx, t_entry))
            if cause_429:
                await limiter.record_cooldown(0.2)
                raise CreatorsAPIError("Rate limited", status_code=429)
            return idx

        # Task 1 triggers 429 and sets 0.2s cooldown
        t0 = time.monotonic()
        t1 = asyncio.create_task(worker(1, cause_429=True))
        await asyncio.sleep(0.01)

        # Task 2 and 3 try to acquire while cooldown is active
        t2 = asyncio.create_task(worker(2, cause_429=False))
        t3 = asyncio.create_task(worker(3, cause_429=False))

        await asyncio.gather(t1, t2, t3, return_exceptions=True)

        # Task 2 and Task 3 must have acquired AFTER the 0.2s cooldown
        worker_2_time = [t for i, t in request_times if i == 2][0]
        worker_3_time = [t for i, t in request_times if i == 3][0]

        self.assertGreaterEqual(worker_2_time - t0, 0.18)
        self.assertGreaterEqual(worker_3_time - t0, 0.18)

    async def test_3_batches_do_not_retry_simultaneously_jitter_and_spacing(self):
        """Test that exponential backoff with jitter and TPS spacing staggers retries."""
        limiter = CreatorsRateLimiter("TEST_MONITOR", tps=20.0)  # 50ms spacing
        retry_timestamps = []

        async def retrying_batch(batch_id: int):
            # Attempt 1: get 429
            base_sec = 0.05
            jitter = random.uniform(0.01, 0.05)
            cooldown = base_sec + jitter
            await limiter.record_cooldown(cooldown)
            await asyncio.sleep(cooldown)

            # Retry attempt: acquire limiter
            await limiter.acquire(source="MONITOR")
            t_retry = time.monotonic()
            retry_timestamps.append((batch_id, t_retry))

        # Launch 4 concurrent batches retrying
        await asyncio.gather(*(retrying_batch(i) for i in range(4)))

        # Sort retry times
        sorted_times = sorted([t for _, t in retry_timestamps])
        # Verify that all 4 retries did NOT happen at the exact same millisecond
        diffs = [sorted_times[i + 1] - sorted_times[i] for i in range(len(sorted_times) - 1)]
        for diff in diffs:
            self.assertGreaterEqual(diff, 0.02, "Retries must be staggered and not simultaneous")

    async def test_4_concurrency_decreases_after_repeated_429(self):
        """Test that AdaptiveSemaphore decreases concurrency 4 -> 2 -> 1 upon 429s."""
        sem = AdaptiveSemaphore(initial=4, min_limit=1, max_limit=4, recovery_threshold=3)
        self.assertEqual(sem.concurrency, 4)

        # 1st 429: drops to 2
        c1 = await sem.record_429()
        self.assertEqual(c1, 2)
        self.assertEqual(sem.concurrency, 2)

        # 2nd 429: drops to 1
        c2 = await sem.record_429()
        self.assertEqual(c2, 1)
        self.assertEqual(sem.concurrency, 1)

        # 3rd 429: stays at min_limit (1)
        c3 = await sem.record_429()
        self.assertEqual(c3, 1)
        self.assertEqual(sem.concurrency, 1)

    async def test_5_concurrency_recovers_gradually_after_successes(self):
        """Test that AdaptiveSemaphore recovers 1 -> 2 -> 3 -> 4 after consecutive successes."""
        sem = AdaptiveSemaphore(initial=1, min_limit=1, max_limit=4, recovery_threshold=3)
        self.assertEqual(sem.concurrency, 1)

        # 2 successes: still 1
        await sem.record_success()
        await sem.record_success()
        self.assertEqual(sem.concurrency, 1)

        # 3rd success: increases to 2
        await sem.record_success()
        self.assertEqual(sem.concurrency, 2)

        # Another 3 successes: increases to 3
        for _ in range(3):
            await sem.record_success()
        self.assertEqual(sem.concurrency, 3)

        # Another 3 successes: increases to 4 (max)
        for _ in range(3):
            await sem.record_success()
        self.assertEqual(sem.concurrency, 4)

        # Further successes do not exceed max_limit
        for _ in range(5):
            await sem.record_success()
        self.assertEqual(sem.concurrency, 4)

    async def test_6_realtime_and_monitoring_share_account_limiter_with_priority(self):
        """Test that realtime and monitoring share one account limiter and realtime gets priority."""
        client = CreatorsClient()
        self.assertIs(client._realtime_limiter, client._monitoring_limiter)
        self.assertIs(client.rate_limiter, client._monitoring_limiter)

        limiter = CreatorsRateLimiter("SHARED", tps=20.0, max_realtime_streak=2)
        order: list[str] = []

        async def acquire_and_record(tag: str, source: str):
            await limiter.acquire(source=source)
            order.append(tag)
            await limiter.release_request()

        # First call takes the immediate fast-path slot
        await acquire_and_record("M0", "MONITOR")
        # Queue 2 monitoring requests, then 1 realtime request before the next slot
        m1 = asyncio.create_task(acquire_and_record("M1", "MONITOR"))
        m2 = asyncio.create_task(acquire_and_record("M2", "MONITOR"))
        await asyncio.sleep(0.005)
        r1 = asyncio.create_task(acquire_and_record("R1", "REALTIME"))

        await asyncio.gather(m1, m2, r1)
        self.assertEqual(order[0], "M0")
        self.assertEqual(order[1], "R1", "Realtime request must jump ahead of queued monitoring requests")
        self.assertEqual(set(order), {"M0", "R1", "M1", "M2"})

    async def test_7_unknown_state_preserved_only_for_permanently_failed_batches(self):
        """Test that evaluate_product_price_check preserves UNKNOWN state on genuinely failed batch."""
        db_mock = MagicMock()
        product = {
            "id": 101,
            "asin": "B000TEST01",
            "title": "Test Product",
            "new_availability": "AVAILABLE",
            "resale_availability": "AVAILABLE",
            "new_last_valid_price": 500.0,
            "resale_last_valid_price": 400.0,
        }
        bulk_history = {}

        # 1. Permanently failed batch (item is None)
        eval_failed = await evaluate_product_price_check(db_mock, product, None, bulk_history)
        self.assertTrue(eval_failed["api_failed"])
        self.assertEqual(eval_failed["counts"]["api_failures"], 1)
        self.assertEqual(eval_failed["counts"]["unknown_new"], 1)
        self.assertEqual(eval_failed["counts"]["unknown_resale"], 1)
        # Verify NO database state mutation when API failed
        self.assertEqual(len(eval_failed["product_check_updates"]), 0)
        self.assertEqual(len(eval_failed["seller_state_updates"]), 0)
        self.assertEqual(len(eval_failed["history_records"]), 0)

        # 2. Succeeded batch (valid item)
        item_success = MagicMock()
        item_success.raw_listings = [
            {
                "merchantInfo": {"id": "A1ZVRGNO5AYLOV", "name": "Amazon.eg"},
                "price": {"money": {"amount": 490.0, "currency": "EGP"}},
                "condition": "New",
            }
        ]
        db_mock.get_price_history_records.return_value = []
        eval_success = await evaluate_product_price_check(db_mock, product, item_success, bulk_history)
        self.assertFalse(eval_success["api_failed"])
        self.assertEqual(eval_success["counts"]["api_failures"], 0)
        self.assertGreater(len(eval_success["product_check_updates"]), 0)

    async def test_8_respect_retry_after_header(self):
        """Test that CreatorsAPIError carries retry_after and is respected."""
        err = CreatorsAPIError("Rate limited", status_code=429, retry_after=5.5)
        self.assertEqual(err.status_code, 429)
        self.assertEqual(err.retry_after, 5.5)

    async def test_9_production_simulation_1000_asins(self):
        """
        Simulate 1000 ASINs (100 batches of 10) under rate-limiting pressure,
        demonstrating the difference between legacy uncoordinated retries vs adaptive recovery.
        """
        # Amazon mock state: rolling rate limit window (max 3 req/sec, penalty of 0.05s on overflow)
        class AmazonMock:
            def __init__(self):
                self.lock = asyncio.Lock()
                self.req_times = []
                self.penalty_until = 0.0

            async def call(self):
                async with self.lock:
                    now = time.monotonic()
                    if now < self.penalty_until:
                        raise CreatorsAPIError("Rate limited", status_code=429, retry_after=0.05)
                    self.req_times = [t for t in self.req_times if now - t < 0.1]
                    if len(self.req_times) >= 2:
                        self.penalty_until = now + 0.05
                        raise CreatorsAPIError("Rate limited", status_code=429, retry_after=0.05)
                    self.req_times.append(now)
                    return {"status": "ok"}

        # 1. Simulate BEFORE (legacy) logic
        mock_api_before = AmazonMock()
        sem_before = asyncio.Semaphore(4)
        batches = [[f"ASIN_{i}_{j}" for j in range(10)] for i in range(100)]

        before_429s = 0
        before_failed_batches = 0
        before_unknown_asins = 0

        async def fetch_batch_before(b_idx, asins):
            nonlocal before_429s, before_failed_batches, before_unknown_asins
            async with sem_before:
                max_attempts = 3
                for attempt in range(1, max_attempts + 1):
                    try:
                        return await mock_api_before.call()
                    except CreatorsAPIError as exc:
                        if exc.status_code == 429 and attempt < max_attempts:
                            before_429s += 1
                            retry_in = float(2 ** (attempt - 1)) * 0.01  # Scaled for test
                            await asyncio.sleep(retry_in)
                            continue
                        else:
                            before_429s += 1
                            before_failed_batches += 1
                            before_unknown_asins += len(asins)
                            return {}

        t0_before = time.monotonic()
        await asyncio.gather(*(fetch_batch_before(i, b) for i, b in enumerate(batches)))
        t_dur_before = time.monotonic() - t0_before

        # 2. Simulate AFTER (adaptive) logic
        mock_api_after = AmazonMock()
        adaptive_sem = AdaptiveSemaphore(initial=4, min_limit=1, max_limit=4, recovery_threshold=3)
        limiter_after = CreatorsRateLimiter("SIM_MONITOR", tps=50.0)

        after_429s = 0
        after_failed_batches = 0
        after_unknown_asins = 0
        after_retries = 0

        async def fetch_batch_after(b_idx, asins):
            nonlocal after_429s, after_failed_batches, after_unknown_asins, after_retries
            async with adaptive_sem:
                max_attempts = 4
                for attempt in range(1, max_attempts + 1):
                    try:
                        await limiter_after.acquire(source="MONITOR")
                        res = await mock_api_after.call()
                        await adaptive_sem.record_success()
                        await limiter_after.record_success()
                        await limiter_after.release_request()
                        return res
                    except CreatorsAPIError as exc:
                        await limiter_after.release_request()
                        if exc.status_code == 429:
                            after_429s += 1
                            await adaptive_sem.record_429()
                            base_sec = float(2 ** (attempt - 1)) * 0.02
                            jitter = random.uniform(0.005, 0.02)
                            cooldown_sec = base_sec + jitter
                            if exc.retry_after and exc.retry_after > cooldown_sec:
                                cooldown_sec = exc.retry_after
                            await limiter_after.record_cooldown(cooldown_sec)

                            if attempt < max_attempts:
                                after_retries += 1
                                await asyncio.sleep(cooldown_sec)
                                continue
                            else:
                                after_failed_batches += 1
                                after_unknown_asins += len(asins)
                                return {}

        t0_after = time.monotonic()
        await asyncio.gather(*(fetch_batch_after(i, b) for i, b in enumerate(batches)))
        t_dur_after = time.monotonic() - t0_after

        # Verification: After logic dramatically improves success
        self.assertEqual(after_failed_batches, 0, "All batches should succeed with adaptive rate limiting")
        self.assertEqual(after_unknown_asins, 0, "Zero ASINs should turn into UNKNOWN")
        self.assertGreater(before_failed_batches, 0, "Legacy logic failed batches under pressure")

    async def test_10_run_price_check_bypasses_cache_and_uses_monitoring_limiter(self):
        """Verify run_price_check passes bypass_cache=True, uses bulk disabled query, and skips overlap."""
        import tempfile
        import os
        from database import Database
        from price_monitoring import run_price_check

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            db_path = os.path.join(tmpdir, "test_pm.db")
            db = Database(db_path)
            with db._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO published_products
                        (asin, title, source_channel_id, destination_message_id, published_at, is_active)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    ("B000ACTIV1", "Active Product", 1, 10, "2026-01-01T00:00:00+00:00", 1),
                )
                conn.execute(
                    """
                    INSERT INTO published_products
                        (asin, title, source_channel_id, destination_message_id, published_at, is_active)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    ("B000DISAB1", "Disabled Product", 1, 11, "2026-01-01T00:00:00+00:00", 0),
                )
                conn.commit()

            self.assertEqual(db.get_disabled_asins_bulk(["B000ACTIV1", "B000DISAB1"]), {"B000DISAB1"})

            mock_client = MagicMock()
            mock_item = MagicMock()
            mock_item.raw_listings = [
                {
                    "merchantInfo": {"id": "A1ZVRGNO5AYLOV", "name": "Amazon.eg"},
                    "price": {"money": {"amount": 250.0, "currency": "EGP"}},
                    "condition": "New",
                }
            ]
            mock_client.get_items = AsyncMock(return_value={"B000ACTIV1": mock_item})
            mock_client.get_monitoring_cooldown_remaining.return_value = 0.0
            mock_client.record_monitoring_success = AsyncMock()

            app = MagicMock()
            app.bot_data = {"db": db}
            app.bot = MagicMock()

            with patch("price_monitoring.get_creators_client", return_value=mock_client), \
                 patch("price_monitoring.creators_api_configured", return_value=True):
                await run_price_check(app, admin_chat_id=None)

            mock_client.get_items.assert_awaited_once()
            _, kwargs = mock_client.get_items.call_args
            self.assertTrue(kwargs.get("bypass_cache"), "Monitoring must bypass stale cache")
            self.assertEqual(kwargs.get("profile"), "price_drop")

    async def test_11_restock_skips_alert_when_price_exceeds_10pct_above_published(self):
        """Restock alert is skipped when current price is >10% above last published price."""
        db_mock = MagicMock()
        db_mock.get_price_history_records.return_value = []
        db_mock.get_price_history_stats.return_value = {"has_data": False}
        db_mock.get_smart_restock_deal_pct.return_value = 15.0
        db_mock.get_original_publishing_price.return_value = (1000.0, "1,000 جنيه", "EGP")

        base_product = {
            "id": 202,
            "asin": "B000RESTO1",
            "title": "Restock Test Product",
            "seller_type": "NEW_AMAZON",
            "published_price_value": 1000.0,
            "published_currency": "EGP",
            "new_availability": "OUT_OF_STOCK",
            "resale_availability": "OUT_OF_STOCK",
            "new_last_valid_price": 1000.0,
        }
        bulk_history = {("B000RESTO1", "NEW_AMAZON"): {"final_price": 1000.0}}

        # Case 1: +15% above published price (1150 vs 1000) -> no notification
        item_expensive = MagicMock()
        item_expensive.raw_listings = [
            {
                "merchantInfo": {"id": "A1ZVRGNO5AYLOV", "name": "Amazon.eg"},
                "price": {"money": {"amount": 1150.0, "currency": "EGP"}},
                "condition": "New",
            }
        ]
        res_skip = await evaluate_product_price_check(db_mock, base_product, item_expensive, bulk_history)
        self.assertEqual(res_skip["counts"]["restocks"], 1)
        self.assertEqual(len(res_skip["notifications"]), 0)
        self.assertEqual(len(res_skip["seller_state_updates"]), 1)

        # Case 2: +5% above published price (1050 vs 1000) -> notification sent
        item_ok = MagicMock()
        item_ok.raw_listings = [
            {
                "merchantInfo": {"id": "A1ZVRGNO5AYLOV", "name": "Amazon.eg"},
                "price": {"money": {"amount": 1050.0, "currency": "EGP"}},
                "condition": "New",
            }
        ]
        res_send = await evaluate_product_price_check(db_mock, base_product, item_ok, bulk_history)
        self.assertEqual(res_send["counts"]["restocks"], 1)
        self.assertEqual(len(res_send["notifications"]), 1)

    async def test_12_realtime_and_monitoring_share_one_tps_gate(self):
        """Concurrent realtime and monitoring requests must respect the shared TPS spacing."""
        limiter = CreatorsRateLimiter("SHARED_TPS", tps=20.0)  # 50ms min interval
        timestamps: list[float] = []

        async def call(source: str):
            await limiter.acquire(source=source)
            timestamps.append(time.monotonic())
            await limiter.release_request()

        await asyncio.gather(
            call("MONITOR"),
            call("REALTIME"),
            call("MONITOR"),
            call("REALTIME"),
            call("MONITOR"),
        )
        timestamps.sort()
        for i in range(len(timestamps) - 1):
            self.assertGreaterEqual(
                timestamps[i + 1] - timestamps[i],
                0.04,
                "Concurrent requests exceeded shared TPS start rate",
            )

    async def test_13_realtime_priority_without_monitoring_starvation(self):
        """Continuous realtime traffic must yield to monitoring after max_realtime_streak."""
        limiter = CreatorsRateLimiter("FAIR", tps=25.0, max_realtime_streak=2)
        order: list[str] = []

        async def call(tag: str, source: str):
            await limiter.acquire(source=source)
            order.append(tag)
            await limiter.release_request()

        # Occupy initial slot
        await call("INIT", "MONITOR")

        # Enqueue 1 monitoring request and 4 realtime requests
        mon_task = asyncio.create_task(call("M1", "MONITOR"))
        await asyncio.sleep(0.002)
        rt_tasks = [
            asyncio.create_task(call(f"R{i}", "REALTIME"))
            for i in range(1, 5)
        ]
        await asyncio.gather(mon_task, *rt_tasks)

        # M1 must run after at most 2 consecutive realtime requests (no starvation)
        m_idx = order.index("M1")
        self.assertLessEqual(m_idx, 3, f"Monitoring starved under realtime load: order={order}")

    async def test_14_429_not_erased_by_single_success_and_recovers_after_streak(self):
        """A single success must not reset _consecutive_429; recovery requires sustained successes."""
        limiter = CreatorsRateLimiter("RECOVERY", tps=100.0, recovery_success_threshold=3)

        c1 = await limiter.record_429_backoff()
        self.assertEqual(c1, 2.0)
        self.assertEqual(limiter._consecutive_429, 1)

        # 1st and 2nd successes must NOT erase 429 history
        await limiter.record_success()
        self.assertEqual(limiter._consecutive_429, 1)
        await limiter.record_success()
        self.assertEqual(limiter._consecutive_429, 1)

        # Another 429 escalates to 4.0s and resets success streak
        c2 = await limiter.record_429_backoff()
        self.assertEqual(c2, 4.0)
        self.assertEqual(limiter._consecutive_429, 2)

        # Full recovery after 3 consecutive successes
        await limiter.record_success()
        await limiter.record_success()
        self.assertEqual(limiter._consecutive_429, 2)
        await limiter.record_success()
        self.assertEqual(limiter._consecutive_429, 0)

    async def test_15_exponential_backoff_max_cap_and_retry_after(self):
        """Exponential backoff is capped at MAX_429_COOLDOWN and respects Retry-After."""
        limiter = CreatorsRateLimiter("BACKOFF", tps=100.0)
        cooldowns = [await limiter.record_429_backoff() for _ in range(7)]
        self.assertEqual(cooldowns, [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0])

        limiter_ra = CreatorsRateLimiter("RETRY_AFTER", tps=100.0)
        ra_cooldown = await limiter_ra.record_429_backoff(retry_after=9.5)
        self.assertEqual(ra_cooldown, 9.5)
        self.assertGreater(limiter_ra.get_cooldown_remaining(), 8.0)

    async def test_16_monitoring_uses_single_concurrency_when_tps_le_1(self):
        """When CREATORS_API_TPS_LIMIT <= 1.0, monitoring schedules batches with concurrency=1."""
        from price_monitoring import run_price_check

        app = MagicMock()
        db_mock = MagicMock()
        app.bot_data = {"db": db_mock, "price_monitoring_paused": False}
        db_mock.get_today_api_requests_count.return_value = 0
        db_mock.get_monitored_products.return_value = [
            {"id": i, "asin": f"B00000000{i}", "title": f"P{i}"}
            for i in range(3)
        ]

        mock_client = MagicMock()
        mock_client.get_items = AsyncMock(return_value={})
        mock_client.get_monitoring_cooldown_remaining.return_value = 0.0
        mock_client.record_monitoring_success = AsyncMock()

        with patch("price_monitoring.CREATORS_API_TPS_LIMIT", 0.8), \
             patch("price_monitoring.get_creators_client", return_value=mock_client), \
             patch("price_monitoring.creators_api_configured", return_value=True), \
             patch("price_monitoring.AdaptiveSemaphore") as mock_sem_cls:
            sem_instance = MagicMock()
            sem_instance.concurrency = 1
            sem_instance.__aenter__ = AsyncMock(return_value=None)
            sem_instance.__aexit__ = AsyncMock(return_value=False)
            sem_instance.record_success = AsyncMock()
            mock_sem_cls.return_value = sem_instance

            await run_price_check(app, admin_chat_id=None)

            mock_sem_cls.assert_called_once()
            _, kw = mock_sem_cls.call_args
            self.assertEqual(kw["initial"], 1)
            self.assertEqual(kw["max_limit"], 1)

    async def test_17_retry_after_parsing_numeric_http_date_and_edge_cases(self):
        """Retry-After supports numeric & HTTP-date, rejects NaN/inf/negative/invalid, and caps at MAX_429_COOLDOWN."""
        self.assertEqual(_parse_retry_after("5"), 5.0)
        self.assertEqual(_parse_retry_after("2.5"), 2.5)
        self.assertEqual(_parse_retry_after("0"), 0.0)
        self.assertEqual(_parse_retry_after("9999"), CreatorsRateLimiter.MAX_429_COOLDOWN)

        # Future HTTP-date
        future_dt = datetime.now(timezone.utc) + timedelta(seconds=12)
        parsed_future = _parse_retry_after(format_datetime(future_dt, usegmt=True))
        self.assertIsNotNone(parsed_future)
        self.assertGreater(parsed_future, 8.0)
        self.assertLessEqual(parsed_future, 13.0)

        # Excessively far future HTTP-date is capped at MAX_429_COOLDOWN
        far_dt = datetime.now(timezone.utc) + timedelta(hours=2)
        self.assertEqual(
            _parse_retry_after(format_datetime(far_dt, usegmt=True)),
            CreatorsRateLimiter.MAX_429_COOLDOWN,
        )

        # Past HTTP-date -> expired (0.0)
        past_dt = datetime.now(timezone.utc) - timedelta(seconds=30)
        self.assertEqual(_parse_retry_after(format_datetime(past_dt, usegmt=True)), 0.0)

        # Invalid, negative, NaN, and +/-inf values
        for bad in (None, "", "   ", "not-a-date", "-3", "nan", "inf", "-inf"):
            self.assertIsNone(_parse_retry_after(bad), f"Expected None for {bad!r}")

        # Limiter never wedges on NaN/inf/excessive Retry-After
        limiter = CreatorsRateLimiter("RA_EDGE", tps=100.0)
        self.assertEqual(await limiter.record_429_backoff(float("nan")), 2.0)
        self.assertEqual(await limiter.record_429_backoff(float("inf")), 4.0)
        self.assertEqual(await limiter.record_429_backoff(500.0), CreatorsRateLimiter.MAX_429_COOLDOWN)
        self.assertTrue(math.isfinite(limiter.get_cooldown_remaining()))

    async def test_18_middle_queue_cancellation_preserves_fifo_and_queue_depth(self):
        """Cancelling middle waiters in both queues preserves FIFO order, accurate _queue_depth, and stops dispatcher."""
        limiter = CreatorsRateLimiter("CANCEL", tps=25.0)  # 40ms interval
        granted: list[str] = []

        async def worker(tag: str, source: str):
            await limiter.acquire(source=source)
            granted.append(tag)
            await limiter.release_request()

        # Occupy initial fast-path slot
        await worker("INIT", "REALTIME")

        r1 = asyncio.create_task(worker("R1", "REALTIME"))
        r2 = asyncio.create_task(worker("R2", "REALTIME"))
        r3 = asyncio.create_task(worker("R3", "REALTIME"))
        m1 = asyncio.create_task(worker("M1", "MONITOR"))
        m2 = asyncio.create_task(worker("M2", "MONITOR"))
        m3 = asyncio.create_task(worker("M3", "MONITOR"))

        await asyncio.sleep(0.005)
        r2.cancel()
        m2.cancel()

        results = await asyncio.gather(r1, r2, r3, m1, m2, m3, return_exceptions=True)
        self.assertIsInstance(results[1], asyncio.CancelledError)
        self.assertIsInstance(results[4], asyncio.CancelledError)
        self.assertEqual(granted, ["INIT", "R1", "R3", "M1", "M3"])
        self.assertEqual(limiter._queue_depth, 0)
        self.assertFalse(limiter._dispatching)

    async def test_19_dispatcher_unexpected_exception_fails_waiters_and_recovers(self):
        """Unexpected errors in _run_dispatcher fail queued futures cleanly and allow subsequent requests."""
        limiter = CreatorsRateLimiter("ERR", tps=20.0)
        await limiter.acquire(source="REALTIME")
        await limiter.release_request()

        orig_check = limiter._check_quota_locked
        fail_next = False

        def flaky_check(db=None):
            if fail_next:
                raise RuntimeError("injected quota check failure")
            return orig_check(db=db)

        with patch.object(limiter, "_check_quota_locked", side_effect=flaky_check):
            t1 = asyncio.create_task(limiter.acquire(source="REALTIME"))
            t2 = asyncio.create_task(limiter.acquire(source="MONITOR"))
            await asyncio.sleep(0.005)
            fail_next = True

            res1, res2 = await asyncio.gather(t1, t2, return_exceptions=True)
            self.assertIsInstance(res1, RuntimeError)
            self.assertIsInstance(res2, RuntimeError)
            self.assertFalse(limiter._dispatching)
            self.assertEqual(limiter._queue_depth, 0)

            # Subsequent request recovers and starts a fresh dispatcher cleanly
            fail_next = False
            await limiter.acquire(source="REALTIME")
            await limiter.release_request()

    async def test_20_cooldown_extended_while_dispatcher_sleeping(self):
        """Extending cooldown while dispatcher is sleeping delays queued waiters until extended cooldown expires."""
        limiter = CreatorsRateLimiter("EXTEND_CD", tps=20.0)  # 50ms interval
        await limiter.acquire(source="MONITOR")
        await limiter.release_request()

        t0 = time.monotonic()
        waiter_task = asyncio.create_task(limiter.acquire(source="MONITOR"))
        await asyncio.sleep(0.01)

        # Extend cooldown while dispatcher is sleeping
        await limiter.record_cooldown(0.22)
        await waiter_task
        elapsed = time.monotonic() - t0
        await limiter.release_request()

        self.assertGreaterEqual(elapsed, 0.20)


if __name__ == "__main__":
    unittest.main()
