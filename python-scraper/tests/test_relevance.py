"""
test_relevance.py — Regression guard for search-result relevance scoring.

search_engine.compute_relevance_score decides which scraped result is kept per
platform (pick_best_per_platform drops anything below 0.2). It is a hand-tuned
heuristic — brand-word hits, exact-dose match, wrong-form penalties — so it is
exactly the kind of code a small tweak silently degrades. These tests pin the
behaviours the scoring comments promise.

Run offline:
    python -m unittest tests.test_relevance -v
"""

import asyncio
import os
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

# Allow running unit tests offline even if bs4/playwright aren't installed locally.
try:
    import bs4  # noqa: F401
except ImportError:
    sys.modules.setdefault('bs4', types.SimpleNamespace(BeautifulSoup=object))

try:
    import playwright.async_api  # noqa: F401
except ImportError:
    _pw_mod = types.ModuleType('playwright')
    _pw_async = types.ModuleType('playwright.async_api')
    _pw_async.Browser = object
    _pw_async.BrowserContext = object
    _pw_async.Page = object
    _pw_async.Playwright = object
    _pw_async.async_playwright = None
    _pw_mod.async_api = _pw_async
    sys.modules.setdefault('playwright', _pw_mod)
    sys.modules.setdefault('playwright.async_api', _pw_async)

from search_engine import (
    compute_relevance_score as score,
    pick_best_per_platform,
    UnifiedSearchEngine,
)
from scrapers.apollo import ApolloScraper
from scrapers.netmeds_search import NetmedsSearchScraper
from scrapers.onemg_search import OneMgSearchScraper
from sync_and_scrape import ScrapeAndSync


class TestRelevanceScore(unittest.TestCase):

    def test_exact_brand_and_dose_scores_high(self):
        self.assertGreaterEqual(score("Dolo 650", "Dolo 650 Tablet"), 0.8)

    def test_missing_primary_brand_is_rejected(self):
        # Primary brand absent -> massive penalty, clamped to 0.
        self.assertEqual(score("Dolo 650", "Crocin 650 Tablet"), 0.0)

    def test_wrong_dose_scores_below_exact(self):
        exact = score("Dolo 650", "Dolo 650 Tablet")
        wrong = score("Dolo 650", "Dolo 500 Tablet")
        self.assertLess(wrong, exact)
        # Wrong dose falls under the 0.2 keep threshold used by pick_best.
        self.assertLess(wrong, 0.2)

    def test_injection_penalized_when_not_requested(self):
        tablet = score("Dolo 650", "Dolo 650 Tablet")
        injection = score("Dolo 650", "Dolo 650 Injection")
        self.assertLess(injection, tablet)

    def test_injection_allowed_when_requested(self):
        # If the query itself asks for an injection, no form penalty applies.
        self.assertGreaterEqual(score("Dolo 650 Injection", "Dolo 650 Injection"), 0.8)

    def test_score_is_clamped_to_unit_interval(self):
        # Never exceeds 1.0 nor drops below 0.0, whatever the inputs.
        hi = score("Foo Plus Oral 500", "Foo Plus Oral 500 Tablet")
        lo = score("Foo 500", "Bar 999 Injection")
        self.assertLessEqual(hi, 1.0)
        self.assertGreaterEqual(hi, 0.0)
        self.assertEqual(lo, 0.0)

    def test_multi_dosage_requires_all_strengths(self):
        exact = score("Amoxyclav 500 125", "Amoxyclav 500mg/125mg Tablet")
        partial = score("Amoxyclav 500 125", "Amoxyclav 500mg Tablet")
        self.assertGreaterEqual(exact, 0.8)
        self.assertLess(partial, exact)
        self.assertLess(partial, 0.3)

    def test_pack_size_matching_and_unit_vs_strip_preference(self):
        s_15 = score("Dolo 650 15s", "Dolo 650 Tablet", "Strip of 15 Tablets")
        s_10 = score("Dolo 650 15s", "Dolo 650 Tablet", "Strip of 10 Tablets")
        self.assertGreater(s_15, s_10)

        vol_100 = score("Benadryl Cough Syrup 100ml", "Benadryl Cough Syrup", "Bottle of 100 ml")
        vol_200 = score("Benadryl Cough Syrup 100ml", "Benadryl Cough Syrup", "Bottle of 200 ml")
        self.assertGreater(vol_100, vol_200)

        picked = pick_best_per_platform("Dolo 650", [
            {
                "platform": "apollo",
                "name": "Dolo 650 Tablet",
                "pack_size": "1 Tablet",
                "sale_price": 2.1,
                "mrp": 2.3,
                "in_stock": True,
                "url": "https://www.apollopharmacy.in/1",
            },
            {
                "platform": "apollo",
                "name": "Dolo 650 Tablet",
                "pack_size": "Strip of 15 Tablets",
                "sale_price": 31.0,
                "mrp": 35.0,
                "in_stock": True,
                "url": "https://www.apollopharmacy.in/15",
            },
        ])
        self.assertEqual(len(picked), 1)
        self.assertEqual(picked[0]["pack_size"], "Strip of 15 Tablets")


class TestScraperParsingAndOutliers(unittest.TestCase):

    def test_apollo_extract_prices_filters_per_unit_and_savings(self):
        mrp, sale = ApolloScraper.extract_prices(
            "Dolo 650 Tablet Strip of 15 Tablets ₹2.10/tablet Save ₹4.50 ₹30.50 MRP ₹35.00"
        )
        self.assertEqual(sale, 30.5)
        self.assertEqual(mrp, 35.0)

        mrp2, sale2 = ApolloScraper.extract_prices(
            "Extra ₹10 cashback ₹120 MRP ₹150"
        )
        self.assertEqual(sale2, 120.0)
        self.assertEqual(mrp2, 150.0)

    def test_onemg_search_api_payload_parser(self):
        scraper = OneMgSearchScraper()
        payload = {
            "search_results": [
                {"type": "allopathy", "name": "Paracetamol Substitutes"},
                {
                    "id": 123,
                    "type": "sku",
                    "name": "Dolo 650 Tablet",
                    "url": "/drugs/dolo-650-tablet-74467",
                    "label": "strip of 15 tablets",
                    "manufacturer_name": "Micro Labs Ltd",
                    "available": True,
                    "image": "https://img.1mg.com/dolo.jpg",
                    "prices": {"mrp": "35.05", "discounted_price": "30.2"},
                },
            ]
        }
        parsed = scraper.parse_search_api_payload(payload)
        self.assertEqual(len(parsed), 1)
        item = parsed[0]
        self.assertEqual(item["name"], "Dolo 650 Tablet")
        self.assertEqual(item["url"], "https://www.1mg.com/drugs/dolo-650-tablet-74467")
        self.assertEqual(item["mrp"], 35.05)
        self.assertEqual(item["sale_price"], 30.2)
        self.assertEqual(item["pack_size"], "strip of 15 tablets")
        self.assertEqual(item["manufacturer"], "Micro Labs Ltd")
        self.assertTrue(item["in_stock"])

    def test_netmeds_direct_pdp_helper_extracts_mrp_and_pack(self):
        scraper = NetmedsSearchScraper()

        class _FakeTag:
            def __init__(self, text, attrs=None):
                self._text = text
                self._attrs = attrs or {}

            def get_text(self, *args, **kwargs):
                return self._text

            def get(self, key, default=None):
                return self._attrs.get(key, default)

        class _FakeSoup:
            def __init__(self, mapping):
                self._map = mapping

            def select_one(self, selector):
                for key in selector.split(","):
                    k = key.strip()
                    if k in self._map:
                        return self._map[k]
                return None

            def find(self, *args, **kwargs):
                return None

            def get_text(self, *args, **kwargs):
                return "Dolo 650 Tablet Add to Cart"

        soup = _FakeSoup({
            "h1.black-txt": _FakeTag("Dolo 650 Tablet 15'S"),
            "span.final-price": _FakeTag("Rs. 29.80"),
            ".price-box del": _FakeTag("M.R.P.: Rs. 35.05"),
            ".drug-varient": _FakeTag("15 Tablets in Strip"),
            ".drug-manu": _FakeTag("By Micro Labs Ltd"),
            'meta[property="og:image"]': _FakeTag("", {"content": "https://cdn.netmeds.com/dolo.jpg"}),
        })
        item = scraper._parse_direct_pdp_soup(soup, "https://www.netmeds.com/prescriptions/dolo-650")
        self.assertIsNotNone(item)
        self.assertEqual(item["sale_price"], 29.8)
        self.assertEqual(item["mrp"], 35.05)
        self.assertEqual(item["pack_size"], "15 Tablets in Strip")
        self.assertEqual(item["manufacturer"], "Micro Labs Ltd")

    def test_sanitize_prices_drops_both_high_and_low_unit_outliers(self):
        matches = [
            {"platform": "1mg", "name": "Dolo 650", "sale_price": 30.0, "mrp": 35.0},
            {"platform": "pharmeasy", "name": "Dolo 650", "sale_price": 31.0, "mrp": 35.0},
            {"platform": "netmeds", "name": "Dolo 650", "sale_price": 29.5, "mrp": 35.0},
            {"platform": "apollo", "name": "Dolo 650 (1 Tab leak)", "sale_price": 2.1, "mrp": 2.3},
            {"platform": "medplus", "name": "Dolo 650 (bulk 100x)", "sale_price": 1200.0, "mrp": 1400.0},
        ]
        cleaned = ScrapeAndSync._sanitize_prices(matches)
        platforms = [m["platform"] for m in cleaned]
        self.assertEqual(sorted(platforms), ["1mg", "netmeds", "pharmeasy"])


class TestValidationAndBatchHelpers(unittest.TestCase):

    def _make_stub_sync(self):
        sync = ScrapeAndSync.__new__(ScrapeAndSync)
        sync.engine = MagicMock()
        sync.engine.dead_platforms.return_value = set()
        sync.clinical_fetcher = MagicMock()
        sync.pdp_fetcher = MagicMock()
        sync.db = MagicMock()
        sync.medicines_col = MagicMock()
        sync.prices_col = MagicMock()
        sync.history_col = MagicMock()
        sync.client = MagicMock()
        return sync

    def test_validate_matches_accepts_healthy_peers_when_1mg_returns_empty(self):
        sync = self._make_stub_sync()
        sync.engine.search_1mg_async = AsyncMock(return_value=[])
        candidates = [
            {"platform": "pharmeasy", "name": "Dolo 650 Strip", "sale_price": 30.0},
            {"platform": "truemeds", "name": "Paracip 650 Tablet", "composition": "Paracetamol (650mg)", "sale_price": 25.0},
            {"platform": "platinumrx", "name": "Wrong Drug 500", "composition": "Azithromycin (500mg)", "sale_price": 60.0},
        ]
        kept = asyncio.run(sync._validate_matches("Dolo 650", candidates, "Paracetamol (650mg)", is_new=False))
        kept_platforms = [m["platform"] for m in kept]
        self.assertEqual(kept_platforms, ["pharmeasy", "truemeds"])

    def test_dead_platforms_tracking_in_engine(self):
        eng = UnifiedSearchEngine.__new__(UnifiedSearchEngine)
        eng._platform_stats = {
            "1mg": {"searched": 6, "found": 0, "errors": 0, "consecutive_empty": 6},
            "apollo": {"searched": 3, "found": 0, "errors": 3, "consecutive_empty": 3},
            "netmeds": {"searched": 6, "found": 4, "errors": 0, "consecutive_empty": 0},
            "medplus": {"searched": 2, "found": 0, "errors": 1, "consecutive_empty": 2},
        }
        self.assertEqual(eng.dead_platforms(min_queries=5), {"1mg", "apollo"})

    def test_scrape_new_batch_async_reuses_single_shutdown(self):
        sync = self._make_stub_sync()
        sync.engine._platform_stats = {}
        sync.engine.drift_alarm.return_value = []
        sync.engine.shutdown_async = AsyncMock()
        sync._process_medicine = AsyncMock(side_effect=[True, False])

        with patch("sync_and_scrape.asyncio.sleep", new=AsyncMock()):
            res = asyncio.run(sync.scrape_new_batch_async(["Dolo 650", "Missing 100"]))

        self.assertEqual(res, {"Dolo 650": True, "Missing 100": False})
        sync.engine.shutdown_async.assert_awaited_once()

    def test_force_clinical_updates_normalized_salt_and_passes_dead_platforms(self):
        sync = self._make_stub_sync()
        sync.engine.search_all_async = AsyncMock(return_value=[
            {
                "platform": "pharmeasy",
                "name": "Dolo 650 Tablet",
                "url": "https://pharmeasy.in/dolo-650",
                "mrp": 35.0,
                "sale_price": 30.0,
                "in_stock": True,
                "pack_size": "Strip of 15 Tablets",
            }
        ])
        sync.engine.dead_platforms.return_value = {"1mg"}
        sync.clinical_fetcher.fetch_clinical_data_async = AsyncMock(return_value={
            "composition": "Paracetamol (650mg)",
            "manufacturer": "Micro Labs Ltd",
        })
        sync.medicines_col.find_one.return_value = {
            "_id": "507f1f77bcf86cd799439011",
            "name": "dolo 650",
            "salt": "Paracetamol (650mg)",
        }
        sync.prices_col.find.return_value = []

        with patch("db_queue.finalize_sync_atomic", return_value=(True, "COMMITTED")) as mock_fin, \
             patch("sync_and_scrape.ObjectId", side_effect=lambda x: x):
            ok = asyncio.run(
                sync._process_medicine(
                    "Dolo 650",
                    existing_med_id="507f1f77bcf86cd799439011",
                    force_clinical=True,
                    run_id="run_test_1",
                )
            )

        self.assertTrue(ok)
        sync.medicines_col.update_one.assert_called_once()
        update_doc = sync.medicines_col.update_one.call_args[0][1]["$set"]
        self.assertEqual(update_doc["salt"], "Paracetamol (650mg)")
        self.assertEqual(update_doc["normalized_salt"], "paracetamol")
        self.assertEqual(update_doc["primary_salt_key"], "paracetamol_(650mg)")

        mock_fin.assert_called_once()
        self.assertEqual(mock_fin.call_args.kwargs["dead_platforms"], {"1mg"})

    def test_tube_cream_beats_combo_pack_and_variant_letter_rejects_mismatch(self):
        from search_engine import compute_relevance_score
        tube_score = compute_relevance_score("canesten cream 30gm", "Canesten Tube Of 30Gm Cream")
        combo_score = compute_relevance_score(
            "canesten cream 30gm",
            "Combo Pack of Canesten Cream 30gm and Canesten Antifungal Dusting Powder 100gm",
        )
        self.assertGreaterEqual(tube_score, 0.9)
        self.assertLess(combo_score, 0.4)

        minokem_n = compute_relevance_score("minokem n 5 solution", "Minokem-N 5% Solution")
        minokem_f = compute_relevance_score(
            "minokem n 5 solution",
            "Minokem-F 5%/0.1% - Bottle of 60ml Solution with Minoxidil and Finasteride",
        )
        self.assertEqual(minokem_n, 1.0)
        self.assertLess(minokem_f, 0.6)

    def test_explicit_letter_suffix_rejects_other_variants(self):
        for query in ("Gabavir M Tablet", "GABAVIR M TAB(ALU-ALU)"):
            self.assertEqual(score(query, "Gabavir NT 400/10mg Tablet 10s"), 0)
            self.assertEqual(score(query, "Gabavir-NT Tablet"), 0)
            self.assertEqual(score(query, "Gabavir Tablet"), 0)
            self.assertGreaterEqual(score(query, "Gabavir-M Tablet"), 0.2)
        self.assertEqual(score("Minokem N 5 Solution", "Minokem-F 5% Solution"), 0)

    def test_apollo_extract_title_skips_pack_badge_lines(self):
        from scrapers.apollo import ApolloScraper
        blocks = [
            "Add",
            "30 gm Cream",
            "Tube",
            "Canesten Cream 30 gm",
            "Fungal Infection • Ringworm • Itching",
            "Extra 18% off",
            "₹94",
        ]
        self.assertEqual(ApolloScraper.extract_title(blocks), "Canesten Cream 30 gm")

    def test_brand_boundary_blocks_dolopar_for_dolo_query(self):
        from search_engine import compute_relevance_score
        self.assertEqual(compute_relevance_score("Dolo 650 Tablet", "Dolo-650 - Strip of 15 Tablets"), 1.0)
        self.assertLess(compute_relevance_score("Dolo 650 Tablet", "Dolopar 650Mg Strip Of 15 Tablets"), 0.2)

    def test_hyphenated_brand_matches_space_separated_titles(self):
        from search_engine import compute_relevance_score
        self.assertGreaterEqual(
            compute_relevance_score("kep-ls syrup", "Kep Ls Bottle Of 100Ml Syrup"), 0.7
        )
        self.assertGreaterEqual(
            compute_relevance_score("kep-ls syrup", "Kep LS Syrup 100ml"), 0.7
        )

    def test_onemg_url_matches_query_rejects_trending_or_other_drug_calls(self):
        self.assertTrue(
            OneMgSearchScraper._url_matches_query(
                "https://www.1mg.com/api/v4/search/all?q=Augmentin+625+Duo+Tablet&city=Gurgaon&per_page=10",
                "Augmentin 625 Duo Tablet",
            )
        )
        self.assertFalse(
            OneMgSearchScraper._url_matches_query(
                "https://www.1mg.com/api/v4/search/all?q=Dolo+650+Tablet&city=Gurgaon",
                "Augmentin 625 Duo Tablet",
            )
        )
        self.assertFalse(
            OneMgSearchScraper._url_matches_query(
                "https://www.1mg.com/api/v4/search/all?city=Gurgaon&types=sku",
                "Augmentin 625 Duo Tablet",
            )
        )

    def test_float_boundary_permite_passes_threshold(self):
        # 0.5 + 0.2 - 0.5 == 0.19999999999999996 in raw IEEE-754 float; rounding ensures >= 0.2 passes
        s = score("permite cream 60gm", "Permite 5 % Cream")
        self.assertEqual(s, 0.2)
        picked = pick_best_per_platform("permite cream 60gm", [
            {
                "platform": "1mg",
                "name": "Permite 5 % Cream",
                "pack_size": "",
                "sale_price": 120.0,
                "mrp": 135.0,
                "in_stock": True,
                "url": "https://www.1mg.com/drugs/permite-5-cream",
            }
        ])
        self.assertEqual(len(picked), 1)
        self.assertEqual(picked[0]["match_percentage"], 20)

    def test_extra_combo_strength_rejected_for_single_strength_query(self):
        # Single-strength "Pan 40 Tablet" must NOT match combo "Jusgo Pan 75 mg/40 mg Tablet"
        combo_score = score("Pan 40 Tablet", "Jusgo Pan 75 mg/40 mg Tablet")
        exact_score = score("Pan 40 Tablet", "PAN 40 Tablet 15's")
        self.assertLess(combo_score, 0.2)
        self.assertGreaterEqual(exact_score, 0.9)
        # Antibiotic total-strength combo sum (625 == 500mg + 125mg) remains valid
        self.assertGreaterEqual(
            score("Augmentin 625 Duo Tablet", "Augmentin 625 Duo 500mg/125mg Tablet"),
            0.8,
        )

    def test_verbose_pharmeasy_names_match_concise_catalog_names(self):
        s_bru = score(
            "brufungin 70mg dry vial of 1 powder for injection",
            "Brufungin 70 Injection",
        )
        s_mica = score(
            "bd mica 50mg dry vial of 1 powder for injection",
            "Bd Mica 50 Injection",
        )
        self.assertGreaterEqual(s_bru, 0.8)
        self.assertGreaterEqual(s_mica, 0.8)

    def test_apollo_fullsearch_api_payload_parser(self):
        scraper = ApolloScraper()
        payload = {
            "errorCode": 0,
            "data": {
                "productDetails": {
                    "products": [
                        {
                            "name": "Dolo-650 Tablet 15's",
                            "urlKey": "dolo-650mg-tablet-15-s",
                            "thumbnail": "/catalog/product/D/O/DOL0026_1_1.jpg",
                            "status": "in-stock",
                            "isPrescriptionRequired": 0,
                            "price": 32.0,
                            "specialPrice": 28.5,
                            "additionalDetails": {"labels": ["Strip", "15 Tablet"]},
                        },
                        {
                            "name": "Augmentin 625 Duo Tablet 10's",
                            "urlKey": "augmentin-duo-625mg-tablet",
                            "thumbnail": "/catalog/product/a/u/aug0004_2.jpg",
                            "status": "out-of-stock",
                            "isPrescriptionRequired": 1,
                            "price": 196.5,
                            "specialPrice": 196.5,
                            "additionalDetails": {"labels": ["10 Tablet"]},
                        },
                    ]
                }
            },
        }
        parsed = scraper.parse_search_api_payload(payload)
        self.assertEqual(len(parsed), 2)
        otc, rx = parsed[0], parsed[1]
        self.assertEqual(otc["url"], "https://www.apollopharmacy.in/otc/dolo-650mg-tablet-15-s")
        self.assertEqual(otc["mrp"], 32.0)
        self.assertEqual(otc["sale_price"], 28.5)
        self.assertEqual(otc["pack_size"], "15 Tablet")
        self.assertTrue(otc["in_stock"])
        self.assertEqual(otc["image_url"], "https://images.apollo247.in/pub/media/catalog/product/D/O/DOL0026_1_1.jpg")
        self.assertEqual(rx["url"], "https://www.apollopharmacy.in/medicine/augmentin-duo-625mg-tablet")
        self.assertFalse(rx["in_stock"])

    def test_onemg_query_variants_and_http_fallback_rescues_brand(self):
        scraper = OneMgSearchScraper()
        variants = scraper._build_query_variants("Augmentin 625 Duo Tablet")
        self.assertEqual(variants, ["Augmentin 625 Duo Tablet", "Augmentin 625 Duo"])

        import asyncio
        calls = []

        def fake_http(q):
            calls.append(q)
            if q == "Augmentin 625 Duo Tablet":
                return [{"name": "Dolo 650 Tablet", "sale_price": 30.8, "mrp": 32.28}]
            return [{"name": "Augmentin 625 Duo Tablet", "sale_price": 188.0, "mrp": 196.65}]

        scraper._fetch_search_api_http_sync = fake_http
        results = asyncio.run(scraper._search_once("Augmentin 625 Duo Tablet"))
        self.assertEqual(calls, ["Augmentin 625 Duo Tablet", "Augmentin 625 Duo"])
        self.assertEqual(results[0]["name"], "Augmentin 625 Duo Tablet")

    def test_slash_pair_unit_inheritance_matches_vymada_combo_sum(self):
        s = score("Vymada 100mg Tablet", "Vymada 100 49/51mg Tablet 14s")
        self.assertGreaterEqual(s, 0.9)
        # Wrong combo strengths must still fail even with unit propagation
        self.assertLess(score("Vymada 100mg Tablet", "Vymada 100 50/500mg Tablet"), 0.3)
        # Distinct numbers without trailing unit stay distinct
        self.assertLess(score("Glycomet-GP 2 Tablet", "Glycomet-GP 2/1000mg Tablet"), 0.2)

    def test_unrequested_variant_modifier_tiebreaker_prefers_plain_skus(self):
        # Plain SKUs must strictly outscore unrequested variant SKUs
        plain_montair = score("Montair LC Tablet", "Montair LC Tablet 15s")
        kid_montair = score("Montair LC Tablet", "Montair Lc Kid Tablet 10s")
        self.assertGreater(plain_montair, kid_montair)

        plain_azith = score("Azithral 500 Tablet", "Azithral 500 Tablet 5s")
        si_azith = score("Azithral 500 Tablet", "Azithral Si 500 Tablet")
        a_azith = score("Azithral 500 Tablet", "Azithral-A Tablet")
        self.assertGreater(plain_azith, si_azith)
        self.assertGreater(plain_azith, a_azith)

        plain_shelcal = score("Shelcal 500 Tablet", "Shelcal 500 Tablet 15s")
        hd_shelcal = score("Shelcal 500 Tablet", "Shelcal HD 500 Tablet")
        self.assertGreater(plain_shelcal, hd_shelcal)

        # Glycomet-GP 2 Forte vs plain; PR/IN fallbacks remain keepable (>= 0.2) when alone
        plain_gly = score("Glycomet-GP 2 Tablet", "Glycomet-GP 2 Tablet 15s")
        forte_gly = score("Glycomet-GP 2 Tablet", "Glycomet Gp Forte 2 Tablet")
        pr_gly = score("Glycomet-GP 2 Tablet", "Glycomet-GP 2 Tablet PR")
        self.assertGreater(plain_gly, forte_gly)
        self.assertGreater(plain_gly, pr_gly)
        self.assertGreaterEqual(pr_gly, 0.2)

        tofajak_in = score("Tofajak 5mg Tablet", "Tofajak-IN 5mg Tablet")
        self.assertGreaterEqual(tofajak_in, 0.2)

        # Packaging "in Strip" must NOT trigger the "-IN" variant penalty
        self.assertEqual(score("Dolo 650 Tablet", "Dolo 650 Tablet in Strip"), 1.0)

    def test_validate_matches_handles_slash_salt_prose_and_hyphen_brand_bypass(self):
        syncer = object.__new__(ScrapeAndSync)
        syncer.engine = None

        # Prose suffix & slash separator in salt normalization (Dolo 650 vs PharmEasy)
        gt = syncer._normalize_salt("paracetamol (acetaminophen) as its main")
        pe = syncer._normalize_salt("paracetamol / acetaminophen")
        self.assertTrue(syncer._is_salt_match(gt, pe))

        # Hyphenated brand-dose & plural form tokenization (Azithral-500 Tablet 5's)
        self.assertEqual(syncer._brand_bypass_tokens("Azithral 500 Tablet"), {"azithral", "500", "tablet"})
        self.assertTrue(
            syncer._brand_bypass_tokens("Azithral 500 Tablet").issubset(
                syncer._brand_bypass_tokens("Azithral-500 Tablets 5's")
            )
        )

        # _validate_matches keeps both inline slash-salt match and hyphenated brand-match bypass
        matches = [
            {
                "platform": "pharmeasy",
                "name": "Dolo 650mg Strip Of 15",
                "composition": "paracetamol / acetaminophen",
                "sale_price": 28.0,
            },
            {
                "platform": "apollo",
                "name": "Azithral-500 Tablet 5's",
                "sale_price": 119.0,
            },
        ]
        syncer._lookup_1mg_salt = AsyncMock(return_value=("ok", "paracetamol / acetaminophen", ""))

        kept_dolo = asyncio.run(
            syncer._validate_matches(
                "Dolo 650 Tablet",
                [matches[0]],
                "paracetamol (acetaminophen) as its main",
                False,
            )
        )
        self.assertEqual(len(kept_dolo), 1)
        self.assertEqual(kept_dolo[0]["platform"], "pharmeasy")

        kept_azith = asyncio.run(
            syncer._validate_matches(
                "Azithral 500 Tablet",
                [matches[1]],
                "Azithromycin (500mg)",
                False,
            )
        )
        self.assertEqual(len(kept_azith), 1)
        self.assertEqual(kept_azith[0]["platform"], "apollo")
        syncer._lookup_1mg_salt.assert_not_awaited()

    def test_numeric_dose_equality_and_unitless_wrong_dose_rejection(self):
        self.assertGreaterEqual(score("Pangraf 1mg Capsule", "Pangraf 1.0 Capsule 10"), 0.8)
        self.assertLess(score("Pangraf 1mg Capsule", "Pangraf 0.5 Capsule 10's"), 0.2)
        self.assertGreaterEqual(score("Asthalin 200mcg Rotacaps", "ASTHAlin Rotacaps"), 0.2)

    def test_single_unit_pack_of_n_allowed_and_incompatible_delivery_forms_rejected(self):
        self.assertGreaterEqual(
            score("Foracort 0.5mg Respules", "Foracort 0.5Mg 2Ml Pack Of 5 Respules"),
            0.8,
        )
        self.assertLess(score("Foracort 0.5mg Respules", "Foracort 0.5Mg Pack Of 2 Bottles"), 0.3)
        self.assertLess(score("Asthalin Rotacaps 200mcg", "Asthalin Inhaler"), 0.2)
        self.assertLess(score("Pangraf 1mg Capsule", "Pangraf Ointment"), 0.2)
        self.assertLess(score("Dolo 650 Tablet", "Dolo 650 Capsule"), 0.2)
        self.assertLess(score("Dolo 650 Tablet", "Dolo 650 Syrup"), 0.2)
        self.assertLess(score("Dolo 650 Tablet", "Dolo 650 Injection"), 0.2)
        self.assertGreaterEqual(score("Vigamox 0.5% Eye Drops", "Vigamox 0.5% Ophthalmic Solution"), 0.5)

    def test_packaging_in_count_unit_ignored_while_variant_in_flagged(self):
        self.assertEqual(score("Dolo 650 Tablet", "Dolo 650 Tablet in 15s Strip"), 1.0)
        self.assertEqual(score("Clexane 40mg Injection", "Clexane 40mg Injection in 50ml Vial"), 1.0)
        self.assertEqual(score("Pan Syrup", "Pan Syrup in 10ml Bottle"), 0.7)
        self.assertEqual(score("Dolo 650 Tablet", "Dolo 650 Tablet in blister pack"), 1.0)
        self.assertEqual(score("Tofajak 5mg Tablet", "Tofajak-IN 5mg Tablet"), 0.82)

    def test_normalize_salt_iu_and_validate_matches_blocks_disjoint_dose_bypass(self):
        syncer = object.__new__(ScrapeAndSync)
        syncer.engine = None
        self.assertEqual(syncer._normalize_salt("Insulin Glargine (100IU)"), "insulin glargine")

        kept = asyncio.run(
            syncer._validate_matches(
                "Pangraf 1mg Capsule",
                [{"platform": "apollo", "name": "Pangraf 0.5 Capsule 10's", "sale_price": 120.0}],
                "Tacrolimus (1mg)",
                False,
            )
        )
        self.assertEqual(kept, [])

    def test_unitless_1mg_capsule_and_trailing_form_count_and_pen_injection(self):
        # Must NOT strip "1 Capsule" out of unitless 1mg product names
        self.assertGreaterEqual(score("Pangraf 1mg Capsule", "Pangraf 1 Capsule"), 0.9)
        self.assertGreaterEqual(score("Pangraf 1mg Capsule", "Pangraf 1 Capsule 10's"), 0.9)

        # Singular/plural form stems + Truemeds trailing form count ("Asthalin Rotacaps 60")
        self.assertGreaterEqual(score("Asthalin Rotacaps 200mcg", "ASTHALIN Rotacap 60's"), 0.2)
        self.assertGreaterEqual(score("Asthalin Rotacaps 200mcg", "Asthalin Rotacaps 60"), 0.2)

        # Pen vs Injection fallback stays >= 0.5 while Disposable Pen strictly wins at 1.0
        pen_score = score(
            "Lantus Solostar 100IU/ml Pen",
            "Lantus Solostar 100IU/ml Disposable Pen 3Ml",
        )
        inj_score = score(
            "Lantus Solostar 100IU/ml Pen",
            "Lantus Solostar 100IU/ml Injection 3 ml",
        )
        self.assertEqual(pen_score, 1.0)
        self.assertGreaterEqual(inj_score, 0.5)
        self.assertLess(inj_score, pen_score)

    def test_validate_matches_combo_sum_exemption_for_brand_bypass(self):
        syncer = object.__new__(ScrapeAndSync)
        syncer.engine = None
        syncer._lookup_1mg_salt = AsyncMock(return_value=("empty", "", ""))
        kept = asyncio.run(
            syncer._validate_matches(
                "Augmentin 625 Duo Tablet",
                [{"platform": "1mg", "name": "Augmentin 500mg/125mg Duo Tablet", "sale_price": 190.0}],
                "Amoxycillin (500mg) + Clavulanic Acid (125mg)",
                False,
            )
        )
        self.assertEqual(len(kept), 1)
        syncer._lookup_1mg_salt.assert_not_awaited()


if __name__ == "__main__":
    unittest.main(verbosity=2)
