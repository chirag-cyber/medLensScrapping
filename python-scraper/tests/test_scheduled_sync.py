"""Offline regressions for recurring, bounded, search-driven syncs."""

import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock
from bson import ObjectId
from pymongo.errors import OperationFailure

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db_queue
import scheduled_runner
from sync_and_scrape import ScrapeAndSync


class QueueRecurrenceTests(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().MEDSAVE
        self.med_id = ObjectId()

    def state(self, hours, status="SUCCESS"):
        self.db.medicine_sync_state.insert_one({
            "_id": self.med_id, "shard_id": 0, "sync_status": status,
            "sync_run_id": None, "last_synced_at": datetime.utcnow() - timedelta(hours=hours),
            "version": 1,
        })

    def test_shard_reclaims_successful_medicine_after_a_day(self):
        self.state(25)
        self.assertEqual(db_queue.claim_batch_atomic(self.db, 0, "next-day", 1), [self.med_id])
        self.assertEqual(self.db.medicine_sync_state.find_one()["sync_run_id"], "next-day")

    def test_shard_leaves_recent_success_and_active_claim_alone(self):
        self.state(1)
        self.assertEqual(db_queue.claim_batch_atomic(self.db, 0, "next-day", 1), [])
        self.db.medicine_sync_state.update_one({}, {"$set": {
            "sync_status": "IN_PROGRESS", "heartbeat_at": datetime.utcnow(),
        }})
        self.assertEqual(db_queue.claim_batch_atomic(self.db, 0, "other", 1), [])

    def test_hot_reclaims_searched_medicine_after_four_hours(self):
        self.state(5)
        self.db.demand_daily_buckets.insert_one({
            "medicine_id": self.med_id, "date": datetime.utcnow().strftime("%Y-%m-%d"),
            "search_hits": 12,
        })
        self.assertEqual(db_queue.claim_hot_batch_atomic(self.db, "hot", 1), [self.med_id])

    def test_hot_skips_recently_synced_searched_medicine(self):
        self.state(1)
        self.db.demand_daily_buckets.insert_one({
            "medicine_id": self.med_id, "date": datetime.utcnow().strftime("%Y-%m-%d"),
            "search_hits": 12,
        })
        self.assertEqual(db_queue.claim_hot_batch_atomic(self.db, "hot", 1), [])

    def test_attempted_failed_medicine_is_not_claimed_again_in_same_run(self):
        self.state(25, "READY")
        self.assertEqual(db_queue.claim_batch_atomic(
            self.db, 0, "run", 1, exclude_ids=[self.med_id]), [])

    def test_hot_claim_continues_after_another_worker_wins_top_candidate(self):
        self.state(25, "READY")
        other_id = ObjectId()
        self.db.medicine_sync_state.insert_one({
            "_id": other_id, "shard_id": 1, "sync_status": "READY", "version": 1,
        })
        for med_id, hits in ((self.med_id, 200), (other_id, 1)):
            self.db.demand_daily_buckets.insert_one({
                "medicine_id": med_id, "date": datetime.utcnow().strftime("%Y-%m-%d"),
                "search_hits": hits,
            })
        original = mongomock.collection.Collection.find_one_and_update

        def concurrent_claim(collection, query, *args, **kwargs):
            if query.get("_id") == self.med_id:
                collection.update_one({"_id": self.med_id}, {"$set": {
                    "sync_status": "IN_PROGRESS", "sync_run_id": "catalog-worker",
                    "heartbeat_at": datetime.utcnow(),
                }})
            return original(collection, query, *args, **kwargs)

        with patch.object(mongomock.collection.Collection, "find_one_and_update", concurrent_claim):
            self.assertEqual(db_queue.claim_hot_batch_atomic(self.db, "hot", 1), [other_id])

    def test_hot_claim_matches_string_medicine_ids_against_objectid_states(self):
        self.state(5)
        self.db.demand_daily_buckets.insert_many([
            {"medicine_id": str(self.med_id), "date": datetime.utcnow().strftime("%Y-%m-%d"), "search_hits": 15},
            {"medicine_id": "not-an-objectid", "date": datetime.utcnow().strftime("%Y-%m-%d"), "search_hits": 99},
        ])
        self.assertEqual(db_queue.claim_hot_batch_atomic(self.db, "hot-str", 5), [self.med_id])
        state = self.db.medicine_sync_state.find_one({"_id": self.med_id})
        self.assertEqual(state["sync_status"], "IN_PROGRESS")
        self.assertEqual(state["sync_run_id"], "hot-str")

    def test_finalize_sync_atomic_marks_missing_non_dead_platforms_stale(self):
        self.state(25, "READY")
        self.db.medicine_sync_state.update_one(
            {"_id": self.med_id},
            {"$set": {"sync_status": "IN_PROGRESS", "sync_run_id": "run-1"}},
        )
        old_time = datetime.utcnow() - timedelta(days=2)
        self.db.prices.insert_many([
            {"medicine_id": self.med_id, "platform": "pharmeasy", "sale_price": 30.0, "in_stock": True, "freshness_state": "Fresh", "scraped_at": old_time},
            {"medicine_id": self.med_id, "platform": "medplus", "sale_price": 25.0, "in_stock": True, "freshness_state": "Fresh", "scraped_at": old_time},
            {"medicine_id": self.med_id, "platform": "1mg", "sale_price": 28.0, "in_stock": True, "freshness_state": "Fresh", "scraped_at": old_time},
        ])
        now = datetime.utcnow()
        mock_client = MagicMock()
        mock_client.is_primary = True
        mock_session = MagicMock()
        mock_client.start_session.return_value.__enter__.return_value = mock_session

        # mongomock rejects non-None session args; wrap collections to drop session while exercising real db_queue logic
        class _Col:
            def __init__(self, inner):
                self._inner = inner
            def with_options(self, **_kw):
                return self
            def find_one(self, *a, session=None, **kw):
                return self._inner.find_one(*a, **kw)
            def update_one(self, *a, session=None, **kw):
                return self._inner.update_one(*a, **kw)
            def update_many(self, *a, session=None, **kw):
                return self._inner.update_many(*a, **kw)
            def insert_many(self, *a, session=None, **kw):
                return self._inner.insert_many(*a, **kw)

        wrapped_db = SimpleNamespace(
            medicine_sync_state=_Col(self.db.medicine_sync_state),
            prices=_Col(self.db.prices),
            price_history=_Col(self.db.price_history),
        )
        ok, reason = db_queue.finalize_sync_atomic(
            mock_client,
            wrapped_db,
            self.med_id,
            "run-1",
            price_entries=[{
                "medicine_id": self.med_id,
                "platform": "pharmeasy",
                "sale_price": 31.0,
                "mrp": 35.0,
                "in_stock": True,
                "freshness_state": "Fresh",
                "scraped_at": now,
            }],
            history_rows=[],
            duration_ms=100,
            dead_platforms={"1mg"},
        )
        self.assertTrue(ok, reason)
        by_platform = {doc["platform"]: doc for doc in self.db.prices.find({"medicine_id": self.med_id})}
        self.assertTrue(by_platform["pharmeasy"]["in_stock"])
        self.assertFalse(by_platform["medplus"]["in_stock"])
        self.assertEqual(by_platform["medplus"]["freshness_state"], "stale_or_delisted")
        # Dead platform row is preserved until platform recovers
        self.assertTrue(by_platform["1mg"]["in_stock"])
        self.assertEqual(by_platform["1mg"]["freshness_state"], "Fresh")


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().MEDSAVE
        self.ids = [ObjectId(), ObjectId()]
        for med_id in self.ids:
            self.db.medicines.insert_one({"_id": med_id, "name": "Example 500 Tablet"})
            self.db.medicine_sync_state.insert_one({
                "_id": med_id, "shard_id": 0, "sync_status": "READY", "version": 1,
            })
        self.scraper = ScrapeAndSync.__new__(ScrapeAndSync)
        self.scraper.db = self.db
        self.scraper.medicines_col = self.db.medicines
        self.scraper.engine = SimpleNamespace(
            shutdown_async=AsyncMock(), drift_alarm=lambda: [], close=lambda: None)
        self.scraper.clinical_fetcher = SimpleNamespace(close=lambda: None)
        self.scraper.client = SimpleNamespace(close=lambda: None)
        self.scraper.last_drift_alarms = []

    def run_sync(self, **kwargs):
        with patch("sync_and_scrape.ScrapeAndSync", return_value=self.scraper):
            return scheduled_runner.run(False, False, False, False, **kwargs)

    def test_failed_items_do_not_fail_scheduled_shard_job(self):
        self.scraper._process_medicine = AsyncMock(return_value=False)
        with patch("sync_and_scrape.asyncio.sleep", new=AsyncMock()):
            self.assertEqual(self.run_sync(mode="shard", limit=2), scheduled_runner.EXIT_OK)
        self.assertEqual(self.db.medicine_sync_state.count_documents({"sync_status": "READY", "sync_failure_count": 1}), 2)

    def test_all_platforms_dead_fails_scheduled_job(self):
        self.scraper._process_medicine = AsyncMock(return_value=False)
        self.scraper.engine.scrapers = [SimpleNamespace(platform_name="1mg")]
        self.scraper.engine.drift_alarm = lambda: [("1mg", "DEAD", "0 hits")]
        with patch("sync_and_scrape.asyncio.sleep", new=AsyncMock()):
            self.assertEqual(self.run_sync(mode="shard", limit=1), scheduled_runner.EXIT_FAIL)

    def test_only_current_medicine_is_claimed_before_scraping(self):
        active_counts = []

        async def process(query, existing_med_id, **kwargs):
            active_counts.append(self.db.medicine_sync_state.count_documents({"sync_status": "IN_PROGRESS"}))
            self.db.medicine_sync_state.update_one({"_id": existing_med_id}, {"$set": {
                "sync_status": "SUCCESS", "last_synced_at": datetime.utcnow(),
            }})
            return True

        self.scraper._process_medicine = process
        with patch("sync_and_scrape.asyncio.sleep", new=AsyncMock()):
            self.assertEqual(self.run_sync(mode="shard", limit=2), scheduled_runner.EXIT_OK)
        self.assertEqual(active_counts, [1, 1])

    def test_time_budget_stops_before_claiming_next_medicine(self):
        clock = [0.0]

        async def process(query, existing_med_id, **kwargs):
            self.db.medicine_sync_state.update_one({"_id": existing_med_id}, {"$set": {
                "sync_status": "SUCCESS", "last_synced_at": datetime.utcnow(),
            }})
            clock[0] = 61.0
            return True

        self.scraper._process_medicine = process
        with patch("scheduled_runner.time.monotonic", side_effect=lambda: clock[0]), \
             patch("sync_and_scrape.asyncio.sleep", new=AsyncMock()):
            self.assertEqual(self.run_sync(mode="shard", limit=2, max_runtime_minutes=1), scheduled_runner.EXIT_OK)
        self.assertEqual(self.db.medicine_sync_state.count_documents({"sync_status": "READY"}), 1)

    def test_discovery_no_match_stays_pending_without_failing_job(self):
        miss_id = self.db.search_misses.insert_one({
            "raw_query": "Unknown 500", "intent": "QUALIFIED_MEDICINE", "status": "PENDING_DISCOVERY",
        }).inserted_id
        self.scraper.scrape_new = lambda query: False
        self.assertEqual(self.run_sync(mode="discover", limit=1), scheduled_runner.EXIT_OK)
        miss = self.db.search_misses.find_one({"_id": miss_id})
        self.assertEqual(miss["status"], "PENDING_DISCOVERY")
        self.assertEqual(miss["discovery_attempts"], 1)

    def test_discovery_caps_retries_and_skips_garbage_queries(self):
        exhausted_id = self.db.search_misses.insert_one({
            "raw_query": "GhostDrug 500",
            "intent": "QUALIFIED_MEDICINE",
            "status": "PENDING_DISCOVERY",
            "discovery_attempts": db_queue.MAX_DISCOVERY_ATTEMPTS - 1,
        }).inserted_id
        short_id = self.db.search_misses.insert_one({
            "raw_query": "ab",
            "intent": "QUALIFIED_MEDICINE",
            "status": "PENDING_DISCOVERY",
        }).inserted_id
        scraped = []

        def scrape(query):
            scraped.append(query)
            return False

        self.scraper.scrape_new = scrape
        self.assertEqual(self.run_sync(mode="discover", limit=5), scheduled_runner.EXIT_OK)
        self.assertEqual(scraped, ["GhostDrug 500"])
        self.assertEqual(self.db.search_misses.find_one({"_id": exhausted_id})["status"], "EXHAUSTED")
        self.assertEqual(self.db.search_misses.find_one({"_id": short_id})["status"], "EXHAUSTED")

    def test_discovery_reuses_single_event_loop_and_browser_across_batch(self):
        self.db.search_misses.insert_many([
            {"raw_query": "MedOne 500", "intent": "QUALIFIED_MEDICINE", "status": "PENDING_DISCOVERY"},
            {"raw_query": "MedTwo 650", "intent": "QUALIFIED_MEDICINE", "status": "PENDING_DISCOVERY"},
        ])
        loops = []

        async def process(query, **_kwargs):
            loops.append(id(asyncio.get_running_loop()))
            return True

        self.scraper._process_medicine = process
        with patch("scheduled_runner.asyncio.sleep", new=AsyncMock()):
            self.assertEqual(self.run_sync(mode="discover", limit=5), scheduled_runner.EXIT_OK)
        self.assertEqual(len(loops), 2)
        self.assertEqual(loops[0], loops[1])
        self.assertEqual(self.scraper.engine.shutdown_async.await_count, 1)

    def test_discovery_success_marks_miss_scraped(self):
        self.db.search_misses.insert_one({
            "raw_query": "Example 500", "intent": "QUALIFIED_MEDICINE", "status": "PENDING_DISCOVERY",
        })
        self.scraper.scrape_new = lambda query: True
        self.assertEqual(self.run_sync(mode="discover", limit=1), scheduled_runner.EXIT_OK)
        self.assertEqual(self.db.search_misses.find_one()["status"], "SCRAPED")

    def test_failing_top_miss_does_not_starve_newer_search_misses(self):
        self.db.search_misses.insert_many([
            {"raw_query": "No match", "intent": "QUALIFIED_MEDICINE", "status": "PENDING_DISCOVERY", "hit_count": 100},
            {"raw_query": "New search", "intent": "QUALIFIED_MEDICINE", "status": "PENDING_DISCOVERY", "hit_count": 1},
        ])
        attempts = []

        def scrape(query):
            attempts.append(query)
            return query == "New search"

        self.scraper.scrape_new = scrape
        self.assertEqual(self.run_sync(mode="discover", limit=1), scheduled_runner.EXIT_OK)
        self.assertEqual(self.run_sync(mode="discover", limit=1), scheduled_runner.EXIT_OK)
        self.assertEqual(attempts, ["No match", "New search"])

    def test_due_failed_miss_rotates_behind_unattempted_miss(self):
        self.db.search_misses.insert_many([
            {"raw_query": "Old failure", "intent": "QUALIFIED_MEDICINE", "status": "PENDING_DISCOVERY", "hit_count": 100,
             "last_discovery_attempt_at": datetime.utcnow() - timedelta(days=3), "next_discovery_at": datetime.utcnow() - timedelta(days=2)},
            {"raw_query": "Never attempted", "intent": "QUALIFIED_MEDICINE", "status": "PENDING_DISCOVERY", "hit_count": 1},
        ])
        self.scraper.scrape_new = lambda query: query == "Never attempted"
        self.assertEqual(self.run_sync(mode="discover", limit=1), scheduled_runner.EXIT_OK)
        self.assertEqual(self.db.search_misses.find_one({"raw_query": "Never attempted"})["status"], "SCRAPED")

    def test_storage_quota_stops_batch_without_attempting_other_medicines(self):
        self.scraper._process_medicine = AsyncMock(side_effect=OperationFailure(
            "you are over your space quota, using 512 MB of 512 MB. Writes are blocked", code=8000))
        with patch("sync_and_scrape.asyncio.sleep", new=AsyncMock()):
            self.assertEqual(self.run_sync(mode="shard", limit=2), scheduled_runner.EXIT_FAIL)
        self.assertEqual(self.scraper._process_medicine.await_count, 1)


class SingleScrapeTests(unittest.TestCase):
    def setUp(self):
        self.scraper = ScrapeAndSync.__new__(ScrapeAndSync)
        self.scraper.engine = SimpleNamespace(shutdown_async=AsyncMock())

    def test_single_scrape_returns_real_outcome(self):
        for outcome in (True, False):
            with self.subTest(outcome=outcome):
                self.scraper._process_medicine = AsyncMock(return_value=outcome)
                self.assertIs(self.scraper.scrape_new("Example 500"), outcome)

    def test_single_scrape_propagates_database_write_failure(self):
        self.scraper._process_medicine = AsyncMock(side_effect=OperationFailure("space quota", code=8000))
        with self.assertRaises(OperationFailure):
            self.scraper.scrape_new("Example 500")


class BrowserManagerLoopTests(unittest.TestCase):
    def test_lock_and_shutdown_work_across_consecutive_event_loops(self):
        from scrapers import browser_manager

        async def use_and_shutdown():
            lock = browser_manager._get_lock()
            async with lock:
                pass
            await browser_manager.shutdown()

        asyncio.run(use_and_shutdown())
        asyncio.run(use_and_shutdown())
        self.assertIsNone(browser_manager._lock)
        self.assertIsNone(browser_manager._lock_loop)


if __name__ == "__main__":
    unittest.main()
