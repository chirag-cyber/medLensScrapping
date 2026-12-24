"""Offline regressions for recurring, bounded, search-driven syncs."""

import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock
from bson import ObjectId
from pymongo.errors import OperationFailure

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db_queue
import scheduled_runner
from sync_and_scrape import ScrapeAndSync


class SchedulerLockTests(unittest.TestCase):
    def test_vendor_and_catalogue_locks_can_both_be_held(self):
        with TemporaryDirectory() as tmp:
            catalogue = Path(tmp) / ".scheduler.lock"
            vendor = Path(tmp) / ".scheduler-vendor-salt.lock"
            self.assertTrue(scheduled_runner.acquire_lock(catalogue))
            self.assertTrue(scheduled_runner.acquire_lock(vendor))
            self.assertFalse(scheduled_runner.acquire_lock(vendor))
            scheduled_runner.release_lock(vendor)
            self.assertTrue(catalogue.exists())
            self.assertTrue(scheduled_runner.acquire_lock(vendor))

    def test_vendor_mode_selects_its_own_lock_and_log(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp)
            with patch("sys.argv", ["scheduled_runner.py", "--mode", "vendor-salt", "--http-only"]), patch.multiple(
                "scheduled_runner", LOCK_FILE=str(state / "runner.lock"), LOG_FILE=str(state / "scheduler.log"),
            ), patch("scheduled_runner._configure_logging") as configure, patch(
                "scheduled_runner.acquire_lock", return_value=True
            ) as acquire, patch("scheduled_runner.release_lock") as release, patch(
                "scheduled_runner.run", return_value=0
            ), self.assertRaises(SystemExit) as exit_result:
                scheduled_runner.main()
            self.assertEqual(exit_result.exception.code, 0)
            acquire.assert_called_once_with(str(state / ".scheduler-vendor-salt.lock"))
            release.assert_called_once_with(str(state / ".scheduler-vendor-salt.lock"))
            configure.assert_called_once_with(str(state / "scheduler-vendor-salt.log"))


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

    def test_catalogue_and_hot_leave_failed_item_in_cooldown(self):
        self.state(25, "READY")
        other_id = ObjectId()
        self.db.medicine_sync_state.insert_one({"_id": other_id, "shard_id": 0, "sync_status": "READY"})
        for medicine_id, hits in ((self.med_id, 100), (other_id, 1)):
            self.db.demand_daily_buckets.insert_one({
                "medicine_id": medicine_id, "date": datetime.utcnow().strftime("%Y-%m-%d"), "search_hits": hits,
            })
        self.assertEqual(db_queue.claim_hot_batch_atomic(self.db, "first", 1), [self.med_id])
        db_queue.mark_sync_failure(self.db, self.med_id, "first", "NO_VALIDATED_PRICES")
        state = self.db.medicine_sync_state.find_one({"_id": self.med_id})
        self.assertGreater(state["next_sync_attempt_at"], datetime.utcnow())
        self.assertEqual(db_queue.claim_hot_batch_atomic(self.db, "next", 1), [other_id])
        self.assertEqual(db_queue.claim_batch_atomic(self.db, 0, "catalogue", 1), [])
        self.db.medicine_sync_state.update_one({"_id": self.med_id}, {
            "$set": {"next_sync_attempt_at": datetime.utcnow() - timedelta(seconds=1)},
        })
        self.assertEqual(db_queue.claim_batch_atomic(self.db, 0, "retry", 1), [self.med_id])

    def test_expired_claim_stops_after_final_attempt(self):
        self.state(25, "IN_PROGRESS")
        self.db.medicine_sync_state.update_one({}, {"$set": {
            "heartbeat_at": datetime.utcnow() - timedelta(hours=1),
            "sync_failure_count": 4,
        }})
        self.assertEqual(db_queue.claim_batch_atomic(self.db, 0, "next", 1), [])
        self.assertEqual(self.db.medicine_sync_state.find_one()["sync_status"], "FAILED")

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

    def test_rebalance_four_to_eight_shards_preserves_locks_and_is_idempotent(self):
        # 16 medicines originally initialized under 4 shards (shard_id in 0..3)
        now = datetime.utcnow().replace(microsecond=0)
        due_at = now + timedelta(hours=6)
        future_lock = now + timedelta(minutes=15)
        docs = []
        for idx in range(16):
            # Pick ObjectIds whose last 4 hex digits cover 0..7 deterministically
            oid = ObjectId(f"65000000000000000000{idx:04x}")
            self.db.medicines.insert_one({"_id": oid, "name": f"Med {idx}"})
            docs.append({
                "_id": oid,
                "shard_id": idx % 4,
                "sync_status": "IN_PROGRESS" if idx == 5 else "READY",
                "lock_until": future_lock if idx == 6 else None,
                "next_due_at": due_at,
                "version": 1,
            })
        self.db.medicine_sync_state.insert_many(docs)

        # First call with total_shards=8 rebalances non-locked/non-active docs across 0..7
        db_queue.initialize_sync_states_if_needed(self.db, total_shards=8)
        states = {d["_id"]: d for d in self.db.medicine_sync_state.find({})}

        # Active IN_PROGRESS (idx=5 -> oid 5) and future lock_until (idx=6 -> oid 6) stay untouched
        self.assertEqual(states[docs[5]["_id"]]["shard_id"], 5 % 4)
        self.assertEqual(states[docs[5]["_id"]]["sync_status"], "IN_PROGRESS")
        self.assertEqual(states[docs[6]["_id"]]["shard_id"], 6 % 4)
        self.assertEqual(states[docs[6]["_id"]]["lock_until"], future_lock)

        # Non-locked upper-shard docs (e.g. idx=4, 7, 12, 13, 14, 15) moved into shards 4..7 and kept next_due_at
        for idx in (4, 7, 12, 13, 14, 15):
            self.assertEqual(states[docs[idx]["_id"]]["shard_id"], idx % 8)
            self.assertEqual(states[docs[idx]["_id"]]["next_due_at"], due_at)

        # Repeated / concurrent calls (and hot-sync default total_shards=4) are idempotent and don't down-rebalance
        db_queue.initialize_sync_states_if_needed(self.db, total_shards=8)
        db_queue.initialize_sync_states_if_needed(self.db, total_shards=4)
        after = {d["_id"]: d for d in self.db.medicine_sync_state.find({})}
        self.assertEqual(after, states)

        # Shards 4..7 can now claim medicines immediately
        self.assertEqual(len(db_queue.claim_batch_atomic(self.db, 7, "shard7-run", 5)), 2)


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


class SubstituteDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().MEDSAVE
        self.med_id = ObjectId()
        self.db.medicines.insert_one({
            "_id": self.med_id,
            "name": "sertanil 100mg",
            "normalized_name": "sertanil 100mg",
            "salt": "Sertraline (100mg)",
        })
        self.db.medicines.insert_one({
            "name": "daxid 100mg tablet",
            "normalized_name": "daxid 100mg tablet",
            "salt": "Sertraline (100mg)",
        })
        self.scraper = ScrapeAndSync.__new__(ScrapeAndSync)
        self.scraper.db = self.db
        self.scraper.medicines_col = self.db.medicines
        self.scraper.prices_col = self.db.prices
        self.scraper.history_col = self.db.price_history
        self.scraper.engine = SimpleNamespace(dead_platforms=lambda: set())
        self.scraper.clinical_fetcher = MagicMock()

    def test_enqueue_discovery_candidates_skips_existing_and_garbage(self):
        queued = db_queue.enqueue_discovery_candidates(
            self.db,
            [
                "Sertane 100mg Tablet",
                "sertane 100mg tablet",
                "Daxid 100mg Tablet",
                "ab",
                "a b c d e f g",
            ],
            parent_med_id=self.med_id,
            expected_salt="Sertraline (100mg)",
        )
        self.assertEqual(queued, ["Sertane 100mg Tablet"])
        doc = self.db.search_misses.find_one({"normalized_query": "sertane 100mg tablet"})
        self.assertEqual(doc["status"], "PENDING_DISCOVERY")
        self.assertEqual(doc["intent"], "QUALIFIED_MEDICINE")
        self.assertEqual(doc["discovery_source"], "substitute_discovery")
        self.assertEqual(
            db_queue.enqueue_discovery_candidates(self.db, ["Sertane 100mg Tablet"], expected_salt="Sertraline (100mg)"),
            [],
        )

    def test_discover_same_salt_candidates_verifies_dropped_brands_and_skips_wrong_drugs(self):
        looked_up = []

        async def fake_lookup(cand_name):
            looked_up.append(cand_name)
            mapping = {
                "Sertane 100mg Tablet": ("ok", "Sertraline (100mg)", "https://www.1mg.com/drugs/sertane"),
                "Sertin 100Mg Tablet": ("ok", "Sertraline (100mg)", "https://www.1mg.com/drugs/sertin"),
                "Sertafake 100mg Tablet": ("ok", "Fluoxetine (20mg)", "https://www.1mg.com/drugs/fake"),
            }
            return mapping.get(cand_name, ("empty", "", ""))

        self.scraper._lookup_1mg_salt = fake_lookup

        all_results = [
            {"platform": "1mg", "name": "Sertanil 100mg Tablet", "sale_price": 100.0},
            {"platform": "apollo", "name": "Sertane 100mg Tablet 10's", "sale_price": 90.0},
            {"platform": "netmeds", "name": "Sertin 100Mg Tablet 10'S", "sale_price": 88.0},
            {"platform": "pharmeasy", "name": "Seradic Tc Strip Of 10 Tablets", "sale_price": 50.0},
            {"platform": "truemeds", "name": "Sertamid Cream 20Gm", "sale_price": 110.0},
            {"platform": "amazon_pharmacy", "name": "Sertafake 100mg Tablet 10's", "sale_price": 75.0},
            {"platform": "platinumrx", "name": "Sertizest 100mg Tablet", "composition": "Sertraline 100mg", "sale_price": 80.0},
        ]
        clinical_info = {
            "substitutes": [
                {"name": "Daxid 100mg Tablet"},
                {"name": "Zosert 100mg Tablet"},
            ]
        }

        queued = asyncio.run(
            self.scraper._discover_same_salt_candidates(
                query="SERTANIL 100MG TABLET",
                med_id=self.med_id,
                all_results=all_results,
                best_matches=[all_results[0]],
                clinical_info=clinical_info,
                existing_med_doc=None,
                ground_truth_salt="Sertraline (100mg)",
                verify_unlabelled=True,
            )
        )
        self.assertEqual(
            queued,
            ["Zosert 100mg Tablet", "Sertizest 100mg Tablet", "Sertane 100mg Tablet", "Sertin 100Mg Tablet"],
        )
        self.assertNotIn("Seradic Tc Strip Of 10 Tablets", looked_up)
        self.assertNotIn("Sertamid Cream 20Gm", looked_up)
        self.assertIsNone(self.db.search_misses.find_one({"normalized_query": "sertin 100mg tablet 10's"}))
        self.assertIsNone(self.db.search_misses.find_one({"normalized_query": "daxid 100mg tablet"}))
        self.assertIsNone(self.db.search_misses.find_one({"normalized_query": "sertafake 100mg tablet"}))

    def test_scrape_new_expand_substitutes_passes_flag_and_expands(self):
        self.scraper.engine = SimpleNamespace(shutdown_async=AsyncMock())
        self.scraper._process_medicine = AsyncMock(return_value=True)
        self.assertTrue(self.scraper.scrape_new("SERTANIL 100MG TABLET", expand_substitutes=True))
        self.scraper._process_medicine.assert_awaited_once_with(
            "SERTANIL 100MG TABLET",
            existing_med_id=None,
            force_clinical=True,
            seed_urls=None,
            verify_dropped_substitutes=True,
            expand_substitutes=True,
        )

    def test_process_medicine_expand_substitutes_inserts_discovered_brands(self):
        self.scraper.client = None
        self.scraper._write_prices_atomic = lambda med_id, price_entries, history_rows: (
            self.db.prices.delete_many({"medicine_id": med_id}),
            self.db.prices.insert_many(price_entries) if price_entries else None,
        )
        self.scraper.pdp_fetcher = SimpleNamespace(fetch_many_async=AsyncMock(return_value=[]))

        async def fake_search_all(q):
            q_low = q.lower()
            if "sertanil" in q_low:
                return [
                    {"platform": "1mg", "name": "Sertanil 100mg Tablet", "url": "https://www.1mg.com/drugs/sertanil", "sale_price": 100.0, "mrp": 110.0},
                    {"platform": "apollo", "name": "Sertane 100mg Tablet 10's", "url": "https://www.apollopharmacy.in/sertane", "sale_price": 90.0, "mrp": 100.0},
                ]
            if "sertane" in q_low:
                return [
                    {"platform": "1mg", "name": "Sertane 100mg Tablet", "url": "https://www.1mg.com/drugs/sertane", "sale_price": 92.0, "mrp": 100.0},
                    {"platform": "apollo", "name": "Sertane 100mg Tablet 10's", "url": "https://www.apollopharmacy.in/sertane", "sale_price": 90.0, "mrp": 100.0},
                ]
            return []

        self.scraper.engine = SimpleNamespace(
            scrapers=[],
            dead_platforms=lambda: set(),
            search_all_async=fake_search_all,
            search_selected_async=AsyncMock(return_value=[]),
            search_1mg_async=AsyncMock(return_value=[{"name": "Sertane 100mg Tablet", "url": "https://www.1mg.com/drugs/sertane"}]),
        )
        self.scraper.clinical_fetcher = SimpleNamespace(
            fetch_clinical_data_async=AsyncMock(return_value={"composition": "Sertraline (100mg)", "substitutes": []})
        )

        with patch("sync_and_scrape.asyncio.sleep", new=AsyncMock()):
            ok = asyncio.run(
                self.scraper._process_medicine(
                    "SERTANIL 100MG TABLET",
                    existing_med_id=None,
                    force_clinical=True,
                    expand_substitutes=True,
                )
            )
        self.assertTrue(ok)
        sertane_doc = self.db.medicines.find_one({"normalized_name": "sertane 100mg tablet"})
        self.assertIsNotNone(sertane_doc)
        self.assertEqual(sertane_doc["salt"], "Sertraline (100mg)")
        self.assertEqual(self.db.prices.count_documents({"medicine_id": sertane_doc["_id"]}), 2)
        miss = self.db.search_misses.find_one({"normalized_query": "sertane 100mg tablet"})
        self.assertEqual(miss["status"], "SCRAPED")


if __name__ == "__main__":
    unittest.main()
