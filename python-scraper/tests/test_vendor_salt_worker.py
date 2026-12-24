"""Offline unit tests for tightened _salt_is_molecular, sync_and_scrape helpers, and vendor_salt_worker."""

import asyncio
import os
import sys
import types
import unittest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from bson.objectid import ObjectId

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from medicine_identity import _normalize_salt_key, _salt_is_molecular
from sync_and_scrape import ScrapeAndSync
import vendor_salt_worker


class _Collection:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def create_index(self, field, unique=False):
        if unique:
            values = [doc.get(field) for doc in self.docs]
            if len(set(values)) != len(values):
                raise ValueError("duplicate queue identities")

    def find(self, query=None):
        return _Cursor(self._filter(query or {}))

    def find_one(self, query=None):
        matches = self._filter(query or {})
        return matches[0] if matches else None

    def find_one_and_update(self, query, update, sort=None, return_document=None):
        matches = self._filter(query)
        if not matches:
            return None
        if sort:
            for field, direction in reversed(sort):
                matches.sort(
                    key=lambda d: (d.get(field) is None, d.get(field) or 0),
                    reverse=(direction < 0),
                )
        doc = matches[0]
        for k, v in (update.get("$set") or {}).items():
            doc[k] = v
        for k, v in (update.get("$inc") or {}).items():
            doc[k] = (doc.get(k) or 0) + v
        return dict(doc)

    def update_one(self, query, update, upsert=False):
        doc = self.find_one(query)
        if not doc:
            return
        for k, v in (update.get("$set") or {}).items():
            doc[k] = v

    def _filter(self, query):
        out = []
        for doc in self.docs:
            if self._matches(doc, query):
                out.append(doc)
        return out

    def _matches(self, doc, query):
        for k, v in query.items():
            if k == "$and":
                if not all(self._matches(doc, sub) for sub in v):
                    return False
                continue
            if k == "$or":
                if not any(self._matches(doc, sub) for sub in v):
                    return False
                continue
            val = doc.get(k)
            if isinstance(v, dict):
                if "$exists" in v:
                    exists = k in doc
                    if exists != v["$exists"]:
                        return False
                if "$lt" in v and not (val is not None and val < v["$lt"]):
                    return False
                if "$lte" in v and not (val is not None and val <= v["$lte"]):
                    return False
                if "$regex" in v:
                    import re

                    flags = re.IGNORECASE if "i" in v.get("$options", "") else 0
                    if not isinstance(val, str) or not re.search(v["$regex"], val, flags):
                        return False
            else:
                if val != v:
                    return False
        return True


class _Cursor(list):
    def sort(self, spec):
        items = list(self)
        for field, direction in reversed(spec):
            items.sort(
                key=lambda d: (d.get(field) is None, d.get(field) or 0),
                reverse=(direction < 0),
            )
        return _Cursor(items)

    def limit(self, n):
        return _Cursor(self[:n])


class _FakeDb:
    def __init__(self, queue_docs=None, med_docs=None):
        self.cols = {
            "vendor_salt_queue": _Collection(queue_docs),
            "medicines": _Collection(med_docs),
            "prices": _Collection([]),
            "price_history": _Collection([]),
        }

    def get_collection(self, name):
        return self.cols[name]


class TestSaltMolecularGuard(unittest.TestCase):
    def test_rejects_english_prose_fragments(self):
        for bad in (
            "is known to affect the",
            "rifaximin is used to treat",
            "may cause drowsiness",
            "this medicine helps relieve",
            "a combination of active",
        ):
            self.assertFalse(_salt_is_molecular(bad), msg=f"Should reject {bad!r}")
            self.assertFalse(
                vendor_salt_worker.is_valid_resolved_salt(bad),
                msg=f"Worker should reject {bad!r}",
            )

    def test_allows_legitimate_multiword_and_vitamin_salts(self):
        for good in (
            "calcium carbonate",
            "sodium para aminosalicylate",
            "ferric ammonium citrate",
            "ergotamine caffeine",
            "paracetamol",
            "rifaximin",
            "vitamin d3",
            "vitamin a",
        ):
            self.assertTrue(_salt_is_molecular(good), msg=f"Should accept {good!r}")
            self.assertTrue(
                vendor_salt_worker.is_valid_resolved_salt(good),
                msg=f"Worker should accept {good!r}",
            )

        self.assertTrue(
            vendor_salt_worker.is_valid_resolved_salt("Rifaximin (400mg)")
        )
        self.assertTrue(
            vendor_salt_worker.is_valid_resolved_salt("Vitamin D3 (60000 IU)")
        )
        self.assertTrue(
            _salt_is_molecular(_normalize_salt_key("Sodium Para-aminosalicylate"))
        )


class TestSyncAndScrapeHelpers(unittest.TestCase):
    def test_inline_composition_accepts_pharmeasy_and_medplus_but_rejects_prose(self):
        syncer = object.__new__(ScrapeAndSync)
        # Stub detail_scraper only when bs4 isn't installed in lightweight env
        fake_detail = types.SimpleNamespace(
            _sanitize_composition=lambda comp: (
                comp.strip()
                if comp and _salt_is_molecular(_normalize_salt_key(comp)) and _salt_is_molecular(comp)
                else ""
            )
        )
        with patch.dict(sys.modules, {"detail_scraper": fake_detail}):
            picked = syncer._pick_valid_inline_composition([
                {"platform": "truemeds", "composition": "is known to affect the"},
                {"platform": "pharmeasy", "composition": "Rifaximin"},
                {"platform": "medplus", "composition": "Paracetamol"},
            ])
            self.assertEqual(picked, "Rifaximin")

            picked_medplus = syncer._pick_valid_inline_composition([
                {"platform": "medplus", "composition": "Calcium Carbonate"},
            ])
            self.assertEqual(picked_medplus, "Calcium Carbonate")

    def test_resolve_pack_size_prefers_clinical_then_priority_platform(self):
        self.assertEqual(
            ScrapeAndSync._resolve_pack_size(
                {"pack_size": "Strip of 10 Tablets"},
                [{"platform": "pharmeasy", "pack_size": "15 tablets"}],
            ),
            "Strip of 10 Tablets",
        )
        self.assertEqual(
            ScrapeAndSync._resolve_pack_size(
                {},
                [
                    {"platform": "netmeds", "pack_size": "10s"},
                    {"platform": "pharmeasy", "pack_size": "Strip of 10 Tablets"},
                ],
            ),
            "Strip of 10 Tablets",
        )


class TestVendorSaltWorker(unittest.TestCase):
    def test_vendor_invoice_dose_is_not_mistaken_for_pack(self):
        from sync_and_scrape import _vendor_invoice_query

        self.assertEqual(
            _vendor_invoice_query("TOFAVIR-5 TAB", "TOFAVIR-5 TAB 1*10", "1*10"),
            ("TOFAVIR-5 TAB", (10, "count"), "tablets"),
        )
        self.assertEqual(
            _vendor_invoice_query("HEPAMINE-FORTE SUSP 1*200MI", "", None),
            ("HEPAMINE-FORTE SUSP", (200, "volume"), "ml"),
        )
        self.assertEqual(
            _vendor_invoice_query("GABAVIR-NT-400 1*10TAB", "", ""),
            ("GABAVIR-NT-400", (10, "count"), "tablets"),
        )
        self.assertEqual(
            _vendor_invoice_query("Example Injection 1g", "", ""),
            ("Example Injection 1g", None, ""),
        )

    def test_reviewed_reference_requires_exact_url_and_labeled_composition(self):
        from scrapers.vendor_reference import fetch_vendor_reference
        url = "https://www.medibuddy.in/order-medicines/tofavir-5mg-tablet-1000628235"
        html = f'''<script type="application/ld+json">{{"@type":"Drug","url":"{url}",
            "name":"Tofavir 5mg Tablet","manufacturer":{{"name":"Sanios Pharmaceuticals"}}}}</script>
            <div><p>Composition</p><p>Tofacitinib(5mg)</p></div>'''
        with patch("scrapers.vendor_reference.requests.get") as request:
            request.return_value = types.SimpleNamespace(status_code=200, text=html)
            result = fetch_vendor_reference(url)
            self.assertEqual(result["composition"], "Tofacitinib(5mg)")
            self.assertEqual(result["name"], "Tofavir 5mg Tablet")
            self.assertFalse(request.call_args.kwargs["allow_redirects"])
            self.assertIsNone(fetch_vendor_reference("https://www.medibuddy.in.example/order-medicines/example-123"))
            request.return_value.text = html.replace("Composition", "Description")
            self.assertIsNone(fetch_vendor_reference(url))

    def test_nadoxin_topical_pack_and_percentage_consensus(self):
        from sync_and_scrape import _existing_vendor_pack_medicine, _vendor_identity, _vendor_pack
        syncer = ScrapeAndSync.__new__(ScrapeAndSync)
        composition = "Mometasone (0.1 %) + Nadifloxacin (1 %) + Terbinafine (1 %)"
        with_basis = "Mometasone 0.1% w/w + Nadifloxacin 1% w/w + Terbinafine 1% w/w"
        query = "NADOXIN PLUS CREAM 10GM"
        rows = [
            {"platform": "truemeds", "name": "Nadoxin Plus Cream 10Gm", "pack_size": "Tube of 10 GM",
             "composition": composition},
            {"platform": "platinumrx", "name": "Nadoxin Plus Cream 10gm", "pack_size": "10 gm",
             "composition": with_basis},
        ]
        self.assertFalse(_vendor_identity(query).strength)
        self.assertEqual(_vendor_identity("Example 1g Injection").strength, ["1:g"])
        self.assertTrue(all(_vendor_pack(row) == (10, "weight") for row in rows))
        self.assertIsNone(_vendor_pack({"name": "Nadoxin Plus Cream"}))
        legacy = {"name": "nadoxin plus cream 10gm", "normalized_name": "nadoxin plus 10gm",
                  "pack_size": "10-g", "strength": "0.1% + 1% + 1%"}
        medicines = MagicMock()
        medicines.find.return_value = [
            {"name": "Nadoxin Plus Cream 15gm", "pack_size": "15 g"},
            {"name": "Nadoxin Plus Cream", "pack_size": "10 g"},
            legacy,
        ]
        self.assertIs(_existing_vendor_pack_medicine(medicines, "Nadoxin Plus Cream", query, (10, "weight")), legacy)
        self.assertEqual(legacy["pack_size"], "10-g")
        self.assertTrue(vendor_salt_worker.is_valid_resolved_salt(with_basis))
        def consensus(matches):
            return syncer._vendor_salt_consensus(query, matches, {}, None, require_percentages=True)
        self.assertEqual(consensus(rows), (composition, ["platinumrx", "truemeds"]))
        self.assertEqual(consensus(rows[:1]), ("", []))
        self.assertEqual(consensus([rows[0], {**rows[1], "composition": with_basis.replace("0.1%", "1%")}]), ("", []))
        self.assertEqual(consensus([rows[0], {**rows[1], "name": "Nadoxin Cream 10gm"}]), ("", []))


    def test_glued_pack_count_and_two_source_strength_are_separate(self):
        from sync_and_scrape import _INVOICE_COUNT_PACK, _vendor_pack, _vendor_strength

        self.assertEqual(_INVOICE_COUNT_PACK.search("KETOFORD DT 10TAB")[1], "10")
        self.assertIsNone(_INVOICE_COUNT_PACK.search("DOLO 650 Tablet"))
        first = {"name": "Ketoford DT 10mg Tablet 10s", "pack_size": "10 Tablet(s) in Strip", "platform": "pharmeasy"}
        second = {**first, "platform": "platinumrx"}
        self.assertEqual(_vendor_pack(first), (10, "count"))
        self.assertEqual(_vendor_strength("Ketoford DT", [first, second]), "10mg")
        self.assertEqual(_vendor_strength("Ketoford DT", [first, first]), "")
        self.assertEqual(_vendor_strength("Ketoford DT", [first, {**second, "name": "Ketoford DT 20mg Tablet"}]), "")
        self.assertEqual(_vendor_strength("Ketoford DT", [first, {**second, "name": "Ketoford MX 10mg Tablet"}]), "")
        self.assertEqual(_vendor_strength("Ketoford DT", [
            {"name": "Ketoford DT Tablet 10", "platform": "truemeds"}, first,
        ]), "")


    def test_new_vendor_request_precedes_popular_retry(self):
        import mongomock
        queue = mongomock.MongoClient().MEDSAVE.vendor_salt_queue
        now = datetime.utcnow()
        queue.insert_many([
            {"identity_key": "retry", "status": "PENDING", "attempts": 0, "hit_count": 10000,
             "created_at": now - timedelta(days=3), "last_attempt_at": now - timedelta(hours=1)},
            {"identity_key": "new", "status": "PENDING", "attempts": 0, "hit_count": 1, "created_at": now},
            {"identity_key": "legacy-requeue", "status": "PENDING", "attempts": 0, "hit_count": 1000,
             "created_at": now - timedelta(days=4), "requeue_count": 2},
        ])
        picked = vendor_salt_worker.claim_next_vendor_salt_item(queue, now=now)
        self.assertEqual(picked["identity_key"], "new")
        self.assertEqual(picked["last_attempt_at"], now.replace(microsecond=now.microsecond // 1000 * 1000))
        for identity in ("legacy-requeue", "retry"):
            picked = vendor_salt_worker.claim_next_vendor_salt_item(queue, now=now)
            self.assertEqual(picked["identity_key"], identity)

    def test_claims_highest_hit_count_resolves_clean_salt_and_pack_size(self):
        now = datetime.utcnow()
        med_id = ObjectId()
        queue_docs = [
            {
                "_id": ObjectId(),
                "identity_key": "dolo 650",
                "raw_query": "dolo 650",
                "original_name": "DOLO 650 15",
                "status": "PENDING",
                "hit_count": 1,
                "attempts": 0,
                "updated_at": now - timedelta(minutes=10),
            },
            {
                "_id": ObjectId(),
                "identity_key": "rifagut 400",
                "raw_query": "rifagut 400",
                "original_name": "RIFAGUT 400 10",
                "status": "PENDING",
                "hit_count": 8,
                "attempts": 0,
                "updated_at": now,
            },
        ]
        med_docs = [
            {
                "_id": med_id,
                "name": "rifagut 400",
                "normalized_name": "rifagut 400",
                "salt": "Rifaximin (400mg)",
                "dosage_form": "Tablet",
                "pack_size": "Strip of 10 Tablets",
                "prescription_status": "Prescription Required",
                "manufacturer": "Sun Pharmaceutical",
            }
        ]
        fake_db = _FakeDb(queue_docs=queue_docs, med_docs=med_docs)

        syncer = MagicMock()
        syncer.engine = MagicMock()
        syncer.engine.shutdown_async = AsyncMock()
        async def scrape(*args, **kwargs):
            med_docs[0].update(salt_verified=True, salt_evidence_sources=["1mg", "pharmeasy"], salt_evidence_salt=med_docs[0]["salt"], salt_evidence_checked_at=datetime.utcnow())
            return True
        syncer._process_medicine = AsyncMock(side_effect=scrape)

        stats = asyncio.run(
            vendor_salt_worker.process_vendor_salt_queue_async(
                fake_db,
                syncer,
                limit=1,
                dry_run=False,
            )
        )

        self.assertEqual(stats["claimed"], 1)
        self.assertEqual(stats["resolved"], 1)
        syncer._process_medicine.assert_awaited_once_with(
            "rifagut 400",
            existing_med_id=None,
            force_clinical=True,
            allow_substitute_discovery=False,
            verify_dropped_substitutes=False,
            expand_substitutes=False,
            require_vendor_consensus=True,
            vendor_invoice_name="RIFAGUT 400 10",
        )
        rifagut_item = queue_docs[1]
        self.assertEqual(rifagut_item["status"], "RESOLVED")
        self.assertEqual(rifagut_item["medsave_id"], str(med_id))
        self.assertEqual(rifagut_item["resolved_salt"], "Rifaximin (400mg)")
        self.assertEqual(rifagut_item["pack_size"], "Strip of 10 Tablets")
        self.assertEqual(rifagut_item["dosage_form"], "Tablet")
        self.assertEqual(queue_docs[0]["status"], "PENDING")

    def test_rejects_prose_salt_and_marks_not_found_after_max_attempts(self):
        now = datetime.utcnow()
        queue_docs = [
            {
                "_id": ObjectId(),
                "identity_key": "rifagut 550",
                "raw_query": "rifagut 550",
                "original_name": "RIFAGUT 550",
                "status": "PENDING",
                "hit_count": 3,
                "attempts": 4,  # 5th attempt -> NOT_FOUND
                "updated_at": now,
            }
        ]
        med_docs = [
            {
                "_id": ObjectId(),
                "name": "rifagut 550",
                "normalized_name": "rifagut 550",
                "salt": "is known to affect the",
            }
        ]
        fake_db = _FakeDb(queue_docs=queue_docs, med_docs=med_docs)
        syncer = MagicMock()
        syncer.engine = MagicMock()
        syncer.engine.shutdown_async = AsyncMock()
        syncer._process_medicine = AsyncMock(return_value=True)

        stats = asyncio.run(
            vendor_salt_worker.process_vendor_salt_queue_async(
                fake_db,
                syncer,
                limit=5,
                dry_run=False,
            )
        )

        self.assertEqual(stats["not_found"], 1)
        self.assertEqual(queue_docs[0]["status"], "NOT_FOUND")
        self.assertEqual(queue_docs[0]["attempts"], 5)

    def test_reclaim_stale_claim_but_not_active_worker(self):
        now = datetime.utcnow()
        active = {"_id": ObjectId(), "identity_key": "active", "status": "PROCESSING", "attempts": 1, "claimed_at": now, "hit_count": 99}
        stale = {"_id": ObjectId(), "identity_key": "stale", "status": "PROCESSING", "attempts": 1,
                 "claimed_at": now - timedelta(minutes=20), "hit_count": 1}
        col = _Collection([active, stale])
        item = vendor_salt_worker.claim_next_vendor_salt_item(col, now=now)
        self.assertEqual(item["identity_key"], "stale")
        self.assertEqual(item["attempts"], 2)
        self.assertTrue(item["claim_token"])
        self.assertIsNone(vendor_salt_worker.claim_next_vendor_salt_item(col, now=now))

    def test_consensus_rejects_conflict_and_wrong_strength(self):
        syncer = object.__new__(ScrapeAndSync)
        first = {"platform": "pharmeasy", "name": "Example 400mg Tablet", "composition": "Rifaximin (400mg)"}
        second = {"platform": "truemeds", "name": "Example 400mg Tablet", "composition": "Rifaximin (400mg)"}
        salt, sources = syncer._vendor_salt_consensus("Example 400mg Tablet", [first, second], {}, None)
        self.assertEqual(salt, "Rifaximin (400mg)")
        self.assertEqual(len(sources), 2)
        self.assertEqual(syncer._vendor_salt_consensus("Example 400mg Tablet", [first], {}, None), ("", []))
        self.assertEqual(syncer._vendor_salt_consensus("Example 400mg Tablet", [first, {**second, "composition": "Rifampicin (400mg)"}], {}, None), ("", []))
        self.assertEqual(syncer._vendor_salt_consensus("Example 400mg Tablet", [first, {**second, "name": "Example 550mg Tablet"}], {}, None), ("", []))

    def test_duplicate_submissions_and_claims_are_atomic(self):
        from concurrent.futures import ThreadPoolExecutor
        import mongomock
        from pymongo.errors import DuplicateKeyError
        col = mongomock.MongoClient().MEDSAVE.vendor_salt_queue
        col.create_index("identity_key", unique=True)
        now = datetime.utcnow()
        def submit(_):
            col.update_one({"identity_key": "same 400"},
                {"$setOnInsert": {"status": "PENDING", "attempts": 0, "next_attempt_at": now},
                 "$inc": {"hit_count": 1}}, upsert=True)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(submit, range(50)))
            self.assertEqual(col.count_documents({}), 1)
            self.assertEqual(col.find_one({})["hit_count"], 50)
            claimed = list(pool.map(lambda _: vendor_salt_worker.claim_next_vendor_salt_item(col, now), range(12)))
        self.assertEqual(sum(item is not None for item in claimed), 1)
        with self.assertRaises(DuplicateKeyError):
            col.insert_one({"identity_key": "same 400"})
        self.assertFalse(vendor_salt_worker.requeue_vendor_salt_item(col, "same 400"))
        col.update_one({"identity_key": "same 400"}, {"$set": {"status": "FAILED"}})
        self.assertTrue(vendor_salt_worker.requeue_vendor_salt_item(col, "same 400"))
        self.assertEqual(col.find_one({})["attempts"], 0)

    def test_dry_run_does_not_mutate_queue(self):
        now = datetime.utcnow()
        queue_docs = [
            {
                "_id": ObjectId(),
                "identity_key": "rifagut 400",
                "raw_query": "rifagut 400",
                "status": "PENDING",
                "hit_count": 2,
                "attempts": 0,
                "updated_at": now,
            }
        ]
        fake_db = _FakeDb(queue_docs=queue_docs)
        syncer = MagicMock()
        syncer.engine = MagicMock()
        syncer.engine.shutdown_async = AsyncMock()

        stats = asyncio.run(
            vendor_salt_worker.process_vendor_salt_queue_async(
                fake_db,
                syncer,
                limit=10,
                dry_run=True,
            )
        )
        self.assertEqual(stats["dry_run_candidates"], 1)
        self.assertEqual(queue_docs[0]["status"], "PENDING")

    def test_main_requires_mongo_url_from_env(self):
        with patch("vendor_salt_worker.load_dotenv"), patch.dict(
            os.environ, {"MONGO_URL": ""}, clear=False
        ):
            code = vendor_salt_worker.main(["--dry-run"])
        self.assertEqual(code, 1)

    def test_http_only_1mg_adapter_never_boots_playwright(self):
        fake_onemg = types.SimpleNamespace(
            _build_query_variants=lambda q: [q],
            _fetch_search_api_http_sync=MagicMock(
                return_value=[{"name": "Rifagut 400 Tablet", "sale_price": 320.0}]
            ),
            _has_brand_hit=lambda q, rows: bool(rows),
            get_page=MagicMock(side_effect=AssertionError("Playwright must not run")),
        )
        fake_onemg_mod = types.SimpleNamespace(OneMgSearchScraper=lambda delay=0: fake_onemg)
        fake_scrapers_pkg = types.ModuleType("scrapers")
        fake_scrapers_pkg.__path__ = []
        with patch.dict(
            sys.modules,
            {"scrapers": fake_scrapers_pkg, "scrapers.onemg_search": fake_onemg_mod},
        ):
            adapter = vendor_salt_worker._OneMgHttpScraper(delay=0)
            rows = asyncio.run(adapter.search_async("Rifagut 400 Tablet"))

        self.assertEqual(len(rows), 1)
        fake_onemg.get_page.assert_not_called()

    def test_detail_scraper_sanitize_composition_rejects_prose(self):
        import importlib.util

        stubs = {}
        if "bs4" not in sys.modules and importlib.util.find_spec("bs4") is None:
            stubs["bs4"] = types.SimpleNamespace(BeautifulSoup=object)
        if importlib.util.find_spec("scrapers") is None:
            pkg = types.ModuleType("scrapers")
            pkg.__path__ = []
            stubs["scrapers"] = pkg
            stubs["scrapers.base"] = types.SimpleNamespace(BaseScraper=object)

        with patch.dict(sys.modules, stubs):
            import detail_scraper

            self.assertEqual(detail_scraper._sanitize_composition("is known to affect the"), "")
            self.assertEqual(detail_scraper._sanitize_composition("Rifaximin is used to treat"), "")
            self.assertEqual(detail_scraper._sanitize_composition("Paracetamol (650mg)"), "Paracetamol (650mg)")
            self.assertEqual(detail_scraper._sanitize_composition("Vitamin D3 (60000 IU)"), "Vitamin D3 (60000 IU)")
            self.assertEqual(
                detail_scraper._sanitize_composition("a combination of Calcium Carbonate and Vitamin D3"),
                "Calcium Carbonate and Vitamin D3",
            )


class TestScheduledRunnerVendorSalt(unittest.TestCase):
    def test_scheduled_runner_vendor_salt_dry_run_and_live_mock(self):
        import scheduled_runner

        now = datetime.utcnow()
        queue_docs = [
            {
                "_id": ObjectId(),
                "identity_key": "rifagut 400",
                "raw_query": "rifagut 400",
                "status": "PENDING",
                "hit_count": 4,
                "attempts": 0,
                "updated_at": now,
            }
        ]
        med_docs = [
            {
                "_id": ObjectId(),
                "name": "rifagut 400",
                "normalized_name": "rifagut 400",
                "salt": "Rifaximin (400mg)",
                "dosage_form": "Tablet",
                "pack_size": "Strip of 10 Tablets",
            }
        ]
        fake_db = _FakeDb(queue_docs=queue_docs, med_docs=med_docs)
        fake_client = MagicMock()
        fake_client.get_database.return_value = fake_db

        fake_syncer = MagicMock()
        fake_syncer.engine = MagicMock()
        fake_syncer.engine.shutdown_async = AsyncMock()
        async def scrape(*args, **kwargs):
            med_docs[0].update(salt_verified=True, salt_evidence_sources=["1mg", "pharmeasy"], salt_evidence_salt=med_docs[0]["salt"], salt_evidence_checked_at=datetime.utcnow())
            return True
        fake_syncer._process_medicine = AsyncMock(side_effect=scrape)
        fake_syncer.last_drift_alarms = []

        with (
            patch("dotenv.load_dotenv"),
            patch.dict(os.environ, {"MONGO_URL": "mongodb://localhost:27017"}, clear=False),
            patch("pymongo.MongoClient", return_value=fake_client),
            patch.object(vendor_salt_worker, "_build_syncer", return_value=fake_syncer),
        ):
            code_dry = scheduled_runner.run(
                update_clinical=False,
                do_dedup=False,
                dedup_apply=False,
                do_llm_backfill=False,
                mode="vendor-salt",
                limit=5,
                dry_run=True,
                http_only=True,
            )
            self.assertEqual(code_dry, scheduled_runner.EXIT_OK)
            self.assertEqual(queue_docs[0]["status"], "PENDING")

            code_live = scheduled_runner.run(
                update_clinical=False,
                do_dedup=False,
                dedup_apply=False,
                do_llm_backfill=False,
                mode="vendor-salt",
                limit=5,
                dry_run=False,
                http_only=True,
            )
            self.assertEqual(code_live, scheduled_runner.EXIT_OK)
            self.assertEqual(queue_docs[0]["status"], "RESOLVED")
            self.assertEqual(queue_docs[0]["resolved_salt"], "Rifaximin (400mg)")

    def test_scheduled_runner_vendor_salt_requires_mongo_url(self):
        import scheduled_runner

        with patch("dotenv.load_dotenv"), patch.dict(os.environ, {"MONGO_URL": ""}, clear=False):
            code = scheduled_runner.run(
                update_clinical=False,
                do_dedup=False,
                dedup_apply=False,
                do_llm_backfill=False,
                mode="vendor-salt",
                dry_run=True,
                http_only=True,
            )
        self.assertEqual(code, scheduled_runner.EXIT_FAIL)

    def test_http_search_engine_exposes_search_1mg_async_and_close(self):
        eng = object.__new__(vendor_salt_worker.VendorHttpSearchEngine)
        eng.timeout_s = 5.0
        eng._platform_stats = {}

        fake_1mg = MagicMock()
        fake_1mg.platform_name = "1mg"
        fake_1mg.search_async = AsyncMock(return_value=[{"platform": "1mg", "name": "Rifagut 400"}])
        fake_pe = MagicMock()
        fake_pe.platform_name = "pharmeasy"
        eng.scrapers = [fake_pe, fake_1mg]

        hits = asyncio.run(eng.search_1mg_async("Rifagut 400"))
        self.assertEqual(len(hits), 1)
        fake_1mg.search_async.assert_awaited_once_with("Rifagut 400")

        eng.close()
        fake_pe.close.assert_called_once()
        fake_1mg.close.assert_called_once()

    def test_vendor_consensus_preserves_unchecked_apollo_price(self):
        import importlib.util
        import pathlib

        stubs = {}
        if "bs4" not in sys.modules and importlib.util.find_spec("bs4") is None:
            stubs["bs4"] = types.SimpleNamespace(BeautifulSoup=object)
        if importlib.util.find_spec("scrapers") is None:
            pkg = types.ModuleType("scrapers")
            pkg.__path__ = []
            stubs["scrapers"] = pkg
            stubs["scrapers.base"] = types.SimpleNamespace(BaseScraper=object)

        med_id = ObjectId()
        med_doc = {
            "_id": med_id,
            "name": "Example 400mg Tablet",
            "normalized_name": "example 400mg tablet",
            "salt": "Rifaximin (400mg)",
            "dosage_form": "Tablet",
        }

        class _MemPrices:
            def __init__(self, rows):
                self.rows = list(rows)

            def find(self, query, projection=None):
                return [
                    dict(r)
                    for r in self.rows
                    if all(r.get(k) == v for k, v in query.items())
                ]

            def delete_many(self, query, session=None):
                def _matches(row):
                    for k, v in query.items():
                        if isinstance(v, dict) and "$in" in v:
                            if row.get(k) not in v["$in"]:
                                return False
                        elif row.get(k) != v:
                            return False
                    return True

                self.rows = [r for r in self.rows if not _matches(r)]

            def insert_many(self, docs, session=None):
                self.rows.extend(dict(d) for d in docs)

        class _MemMeds:
            def find_one(self, query):
                if query.get("_id") == med_id or query.get("normalized_name") == med_doc["normalized_name"]:
                    return dict(med_doc)
                return None

            def find(self, query):
                return []

            def update_one(self, query, update):
                med_doc.update(update.get("$set", {}))

            def insert_one(self, doc):
                return types.SimpleNamespace(inserted_id=med_id)

        class _MemHistory:
            def __init__(self):
                self.rows = []

            def insert_many(self, docs, session=None):
                self.rows.extend(dict(d) for d in docs)

        class _FakeClient:
            def start_session(self):
                raise RuntimeError("standalone test client")

        with patch.dict(sys.modules, stubs):
            import sync_and_scrape

            syncer = object.__new__(sync_and_scrape.ScrapeAndSync)
            syncer.client = _FakeClient()
            syncer.db = None
            syncer.medicines_col = _MemMeds()
            syncer.prices_col = _MemPrices([
                {"medicine_id": med_id, "platform": "apollo", "sale_price": 120.0, "mrp": 150.0},
                {"medicine_id": med_id, "platform": "pharmeasy", "sale_price": 110.0, "mrp": 150.0},
            ])
            syncer.history_col = _MemHistory()

            scrapers = [
                types.SimpleNamespace(platform_name=p)
                for p in ("pharmeasy", "platinumrx", "truemeds", "1mg")
            ]
            pe_match = {
                "platform": "pharmeasy",
                "name": "Example 400mg Tablet",
                "url": "https://pharmeasy.example/1",
                "mrp": 150.0,
                "sale_price": 100.0,
                "composition": "Rifaximin (400mg)",
            }
            tm_match = {
                "platform": "truemeds",
                "name": "Example 400mg Tablet",
                "url": "https://truemeds.example/1",
                "mrp": 150.0,
                "sale_price": 98.0,
                "composition": "Rifaximin (400mg)",
            }

            syncer.engine = types.SimpleNamespace(
                scrapers=scrapers,
                search_all_async=AsyncMock(return_value=[pe_match, tm_match]),
                search_selected_async=AsyncMock(return_value=[]),
            )
            syncer.clinical_fetcher = types.SimpleNamespace(
                fetch_clinical_data_async=AsyncMock(return_value={})
            )
            syncer._pdp_backfill = AsyncMock(side_effect=lambda q, m, e, s: m)
            syncer._validate_matches = AsyncMock(side_effect=lambda q, m, g, is_new=False: m)

            ok = asyncio.run(
                syncer._process_medicine(
                    "Example 400mg Tablet",
                    existing_med_id=None,
                    force_clinical=True,
                    allow_substitute_discovery=False,
                    verify_dropped_substitutes=False,
                    expand_substitutes=False,
                    require_vendor_consensus=True,
                )
            )
            self.assertTrue(ok)
            by_platform = {r["platform"]: r["sale_price"] for r in syncer.prices_col.rows}
            self.assertEqual(by_platform["apollo"], 120.0)
            self.assertEqual(by_platform["pharmeasy"], 100.0)
            self.assertEqual(by_platform["truemeds"], 98.0)

        repo_root = pathlib.Path(__file__).resolve().parents[2]
        workflow_text = (repo_root / ".github/workflows/medlens-azure.yml").read_text()
        self.assertIn(
            "if: env.GITHUB_BROWSER == 'true' || inputs.schedule_run_id != ''",
            workflow_text,
        )
        apache_text = (repo_root / "deploy/medlens-trigger.apache.conf").read_text()
        self.assertIn(
            'ProxyPassMatch "^/_ops/medlens/(proof|hot|daily|discovery|catalogue|vendor-salt)$"',
            apache_text,
        )

    def test_vendor_consensus_no_sane_prices_still_saves_salt_and_pack_size_without_wiping_prices(self):
        import importlib.util

        stubs = {}
        if "bs4" not in sys.modules and importlib.util.find_spec("bs4") is None:
            stubs["bs4"] = types.SimpleNamespace(BeautifulSoup=object)
        if importlib.util.find_spec("scrapers") is None:
            pkg = types.ModuleType("scrapers")
            pkg.__path__ = []
            stubs["scrapers"] = pkg
            stubs["scrapers.base"] = types.SimpleNamespace(BaseScraper=object)

        med_id = ObjectId()
        med_doc = {
            "_id": med_id,
            "name": "Example 400mg Tablet",
            "normalized_name": "example 400mg tablet",
            "salt": "Rifaximin (400mg)",
            "dosage_form": "Tablet",
        }
        stored_prices = [{"medicine_id": med_id, "platform": "apollo", "sale_price": 120.0, "mrp": 150.0}]

        class _MemPrices:
            def find(self, query, projection=None):
                return [dict(r) for r in stored_prices]

            def delete_many(self, query, session=None):
                raise AssertionError("No-price consensus run must not delete existing prices")

            def insert_many(self, docs, session=None):
                raise AssertionError("No-price consensus run must not rewrite prices")

        class _MemMeds:
            def find_one(self, query):
                if query.get("_id") == med_id or query.get("normalized_name") == med_doc["normalized_name"]:
                    return dict(med_doc)
                return None

            def find(self, query):
                return []

            def update_one(self, query, update):
                med_doc.update(update.get("$set", {}))

            def insert_one(self, doc):
                return types.SimpleNamespace(inserted_id=med_id)

        with patch.dict(sys.modules, stubs):
            import sync_and_scrape

            syncer = object.__new__(sync_and_scrape.ScrapeAndSync)
            syncer.client = MagicMock()
            syncer.db = None
            syncer.medicines_col = _MemMeds()
            syncer.prices_col = _MemPrices()
            syncer.history_col = MagicMock()

            pe_match = {
                "platform": "pharmeasy",
                "name": "Example 400mg Tablet",
                "url": "https://pharmeasy.example/1",
                "mrp": 0.0,
                "sale_price": 0.0,
                "pack_size": "Strip of 10 Tablets",
                "composition": "Rifaximin (400mg)",
            }
            tm_match = {
                "platform": "truemeds",
                "name": "Example 400mg Tablet",
                "url": "https://truemeds.example/1",
                "mrp": 0.0,
                "sale_price": 0.0,
                "pack_size": "Strip of 10 Tablets",
                "composition": "Rifaximin (400mg)",
            }
            syncer.engine = types.SimpleNamespace(
                scrapers=[types.SimpleNamespace(platform_name=p) for p in ("pharmeasy", "truemeds")],
                search_all_async=AsyncMock(return_value=[pe_match, tm_match]),
                search_selected_async=AsyncMock(return_value=[]),
            )
            syncer.clinical_fetcher = types.SimpleNamespace(
                fetch_clinical_data_async=AsyncMock(return_value={})
            )
            syncer._pdp_backfill = AsyncMock(side_effect=lambda q, m, e, s: m)
            syncer._validate_matches = AsyncMock(side_effect=lambda q, m, g, is_new=False: m)

            ok = asyncio.run(
                syncer._process_medicine(
                    "Example 400mg Tablet",
                    existing_med_id=None,
                    force_clinical=True,
                    allow_substitute_discovery=False,
                    verify_dropped_substitutes=False,
                    expand_substitutes=False,
                    require_vendor_consensus=True,
                )
            )
            self.assertTrue(ok)
            self.assertTrue(med_doc["salt_verified"])
            self.assertEqual(med_doc["pack_size"], "Strip of 10 Tablets")
            self.assertEqual(stored_prices[0]["sale_price"], 120.0)

    def test_pack_only_lookup_captures_pack_when_salt_and_prices_absent(self):
        import importlib.util

        stubs = {}
        if "bs4" not in sys.modules and importlib.util.find_spec("bs4") is None:
            stubs["bs4"] = types.SimpleNamespace(BeautifulSoup=object)
        if importlib.util.find_spec("scrapers") is None:
            pkg = types.ModuleType("scrapers")
            pkg.__path__ = []
            stubs["scrapers"] = pkg
            stubs["scrapers.base"] = types.SimpleNamespace(BaseScraper=object)

        med_id = ObjectId()
        med_doc = {
            "_id": med_id,
            "name": "PackOnly 200 Tablet",
            "normalized_name": "packonly 200 tablet",
            "salt": "ExistingSalt (200mg)",
            "dosage_form": "Tablet",
        }
        stored_prices = [{"medicine_id": med_id, "platform": "apollo", "sale_price": 85.0, "mrp": 100.0}]

        class _MemPrices:
            def find(self, query, projection=None):
                return [dict(r) for r in stored_prices]

            def delete_many(self, query, session=None):
                raise AssertionError("Pack-only run must not delete existing prices")

            def insert_many(self, docs, session=None):
                raise AssertionError("Pack-only run must not insert prices")

        class _MemMeds:
            def find_one(self, query):
                if query.get("_id") == med_id or query.get("normalized_name") == med_doc["normalized_name"]:
                    return dict(med_doc)
                return None

            def find(self, query):
                return [dict(med_doc)]

            def update_one(self, query, update):
                med_doc.update(update.get("$set", {}))

        with patch.dict(sys.modules, stubs):
            import sync_and_scrape

            syncer = object.__new__(sync_and_scrape.ScrapeAndSync)
            syncer.client = MagicMock()
            syncer.db = None
            syncer.medicines_col = _MemMeds()
            syncer.prices_col = _MemPrices()
            syncer.history_col = MagicMock()
            syncer.engine = types.SimpleNamespace(
                scrapers=[types.SimpleNamespace(platform_name="pharmeasy")],
                search_all_async=AsyncMock(return_value=[{
                    "platform": "pharmeasy",
                    "name": "PackOnly 200 Tablet",
                    "url": "https://pharmeasy.example/packonly",
                    "mrp": 0.0,
                    "sale_price": 0.0,
                    "pack_size": "Strip of 10 Tablets",
                    "composition": "",
                }]),
                search_selected_async=AsyncMock(return_value=[]),
                shutdown_async=AsyncMock(),
            )
            syncer.clinical_fetcher = types.SimpleNamespace(
                fetch_clinical_data_async=AsyncMock(return_value={})
            )
            syncer._pdp_backfill = AsyncMock(side_effect=lambda q, m, e, s: m)
            syncer._validate_matches = AsyncMock(side_effect=lambda q, m, g, is_new=False: m)

            # Salt-mode lookup must still reject missing salt consensus
            salt_ok = asyncio.run(
                syncer._process_medicine(
                    "PackOnly 200 Tablet",
                    existing_med_id=None,
                    force_clinical=True,
                    allow_substitute_discovery=False,
                    verify_dropped_substitutes=False,
                    expand_substitutes=False,
                    require_vendor_consensus=True,
                    allow_pack_only=False,
                )
            )
            self.assertFalse(salt_ok)
            self.assertNotIn("pack_size", med_doc)

            # Pack-only worker run resolves pack_size while leaving salt and apollo price untouched
            now = datetime.utcnow()
            queue_docs = [{
                "_id": ObjectId(),
                "identity_key": "packonly 200|form=tablet",
                "raw_query": "PackOnly 200 Tablet",
                "original_name": "PACKONLY 200 TAB",
                "status": "PENDING",
                "lookup_reason": "pack_size",
                "hit_count": 1,
                "attempts": 0,
                "updated_at": now,
            }]
            fake_db = _FakeDb(queue_docs=queue_docs, med_docs=[med_doc])
            stats = asyncio.run(
                vendor_salt_worker.process_vendor_salt_queue_async(fake_db, syncer, limit=1, dry_run=False)
            )
            self.assertEqual(stats["resolved"], 1)
            self.assertEqual(queue_docs[0]["status"], "RESOLVED")
            self.assertEqual(queue_docs[0]["resolution_kind"], "pack_only")
            self.assertEqual(queue_docs[0]["pack_size"], "Strip of 10 Tablets")
            self.assertEqual(queue_docs[0]["resolved_salt"], "")
            self.assertEqual(med_doc["salt"], "ExistingSalt (200mg)")
            self.assertEqual(med_doc["pack_size"], "Strip of 10 Tablets")
            self.assertEqual(stored_prices[0]["sale_price"], 85.0)

    def test_processing_pack_only_requeues_for_salt_when_pending_salt_rescrape_set(self):
        now = datetime.utcnow()
        queue_docs = [{
            "_id": ObjectId(),
            "identity_key": "racepack 50|form=tablet",
            "raw_query": "RacePack 50 Tablet",
            "original_name": "RACEPACK 50 TAB",
            "status": "PENDING",
            "lookup_reason": "pack_size",
            "hit_count": 1,
            "attempts": 0,
            "updated_at": now,
        }]
        fake_db = _FakeDb(queue_docs=queue_docs, med_docs=[])

        # Use a minimal matched_count-aware update_one wrapper so CAS branches execute faithfully.
        orig_col = fake_db.get_collection("vendor_salt_queue")

        def _cas_match(doc, query):
            for k, v in query.items():
                if isinstance(v, dict):
                    if "$ne" in v and doc.get(k) == v["$ne"]:
                        return False
                elif doc.get(k) != v:
                    return False
            return True

        def _cas_update_one(query, update):
            for doc in orig_col.docs:
                if _cas_match(doc, query):
                    doc.update(update.get("$set", {}))
                    for k in update.get("$unset", {}):
                        doc.pop(k, None)
                    return types.SimpleNamespace(matched_count=1, modified_count=1)
            return types.SimpleNamespace(matched_count=0, modified_count=0)

        orig_col.update_one = _cas_update_one

        syncer = MagicMock()
        syncer.engine = MagicMock()
        syncer.engine.shutdown_async = AsyncMock()
        captured_kwargs = []

        async def _mid_scrape(_query, **kwargs):
            captured_kwargs.append(dict(kwargs))
            # Simulate a missing-salt invoice arriving mid-PROCESSING
            queue_docs[0]["pending_salt_rescrape"] = True
            queue_docs[0]["pending_salt_invoice_ref"] = "inv-salt-mid"
            queue_docs[0]["hit_count"] = 2
            syncer._last_vendor_pack_only = {"pack_size": "Strip of 10 Tablets", "dosage_form": "Tablet"}
            return True

        syncer._process_medicine = AsyncMock(side_effect=_mid_scrape)
        stats = asyncio.run(
            vendor_salt_worker.process_vendor_salt_queue_async(fake_db, syncer, limit=1, dry_run=False)
        )
        self.assertEqual(stats["resolved"], 0)
        self.assertEqual(stats["retried"], 1)
        self.assertTrue(captured_kwargs[0].get("allow_pack_only"))
        self.assertEqual(queue_docs[0]["status"], "PENDING")
        self.assertEqual(queue_docs[0]["lookup_reason"], "salt")
        self.assertEqual(queue_docs[0]["attempts"], 0)
        self.assertEqual(queue_docs[0]["pack_size"], "Strip of 10 Tablets")
        self.assertNotIn("claim_token", queue_docs[0])
        self.assertNotIn("pending_salt_rescrape", queue_docs[0])

        # Also verify failure path with pending_salt_rescrape resets to PENDING salt (not NOT_FOUND)
        queue_docs[0]["attempts"] = 4
        queue_docs[0]["lookup_reason"] = "pack_size"

        async def _mid_fail(_query, **kwargs):
            queue_docs[0]["pending_salt_rescrape"] = True
            syncer._last_vendor_pack_only = None
            return False

        syncer._process_medicine = AsyncMock(side_effect=_mid_fail)
        stats_fail = asyncio.run(
            vendor_salt_worker.process_vendor_salt_queue_async(fake_db, syncer, limit=1, dry_run=False)
        )
        self.assertEqual(stats_fail["not_found"], 0)
        self.assertEqual(queue_docs[0]["status"], "PENDING")
        self.assertEqual(queue_docs[0]["lookup_reason"], "salt")
        self.assertEqual(queue_docs[0]["attempts"], 0)
        self.assertNotIn("pending_salt_rescrape", queue_docs[0])


if __name__ == "__main__":
    unittest.main()
