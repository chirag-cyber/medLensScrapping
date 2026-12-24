"""Offline tests for the HTTP-first price refresh path."""

import asyncio
import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import mongomock
from bson import ObjectId

from scrapers.pdp_fetch import PdpFetcher, _refresh_offer, _refresh_state_offer
from search_engine import UnifiedSearchEngine
from sync_and_scrape import ScrapeAndSync

QUERY = "Dolo 650mg Tablet"
NAME = "Dolo 650mg Tablet 15's"
URL = "https://www.1mg.com/drugs/dolo-650-tablet-74467"


def product_html(**offer_fields):
    offer = {"@type": "Offer", "price": "30", "mrp": "35",
             "priceCurrency": "INR", "availability": "https://schema.org/InStock"}
    offer.update(offer_fields)
    product = {"@type": "Product", "name": NAME, "url": URL, "offers": offer}
    return '<script type="application/ld+json">' + json.dumps(product) + "</script>"


class RefreshOfferTests(unittest.TestCase):
    def test_explicit_price_mrp_and_stock(self):
        row = _refresh_offer(product_html(), URL, {})
        self.assertEqual((row["sale_price"], row["mrp"], row["in_stock"]), (30, 35, True))
        self.assertFalse(_refresh_offer(product_html(availability="https://schema.org/OutOfStock"), URL, {})["in_stock"])

    def test_uncertain_aggregate_or_invalid_price_is_rejected(self):
        for fields in ({"availability": None}, {"price": "NaN"}, {"price": "0"},
                       {"priceCurrency": "USD"}, {"@type": "AggregateOffer"},
                       {"mrp": None}, {"price": "40"}, {"availability": "PreOrder"}):
            with self.subTest(fields=fields):
                self.assertIsNone(_refresh_offer(product_html(**fields), URL, {}))

    def test_unchanged_sale_can_retain_last_mrp(self):
        self.assertEqual(_refresh_offer(product_html(mrp=None), URL, {"sale_price": 30, "mrp": 35})["mrp"], 35)
        self.assertIsNone(_refresh_offer(product_html(mrp=None), URL, {"sale_price": 29, "mrp": 35}))

    def test_mismatched_url_and_related_products_are_rejected(self):
        self.assertIsNone(_refresh_offer(product_html(), URL + "0", {}))
        self.assertIsNone(_refresh_offer(product_html() * 2, URL, {}))

    def test_embedded_state_requires_matching_id_and_same_object(self):
        product = {"id": 74467, "label_name": NAME, "prices": {"discounted_price": 30, "mrp": 35},
                   "available": True}
        def state(node):
            return "<script>window.__PRELOADED_STATE__ = " + json.dumps(node) + ";</script>"
        self.assertEqual(_refresh_state_offer(state(product), URL)["sale_price"], 30)
        self.assertIsNone(_refresh_state_offer(state({**product, "id": 74468}), URL))
        self.assertIsNone(_refresh_state_offer(state([{**product, "available": None}, {"available": True}]), URL))
        self.assertIsNone(_refresh_state_offer(state([product, {**product, "available": False}]), URL))

    def test_onemg_actual_preloaded_state_shape(self):
        sku = {"id": 74467, "name": NAME, "price": 35, "discountedPrice": 30,
               "available": True, "quantityProduct": "15 tablets in 1 strip"}
        state = {"drugPage": {"drugInfo": {"sku": sku}}}
        html = "<script>window.PRELOADED_STATE = " + json.dumps([json.dumps(state)]) + ";</script>"
        row = _refresh_state_offer(html, URL)
        self.assertEqual((row["sale_price"], row["mrp"], row["pack_size"]), (30, 35, "15 tablets in 1 strip"))
        self.assertIsNone(_refresh_state_offer(html, URL + "0"))

    def test_current_onemg_price_panel_excludes_membership_price(self):
        sku = {"id": 74467, "name": NAME}
        prices = {"sku_id": 74467, "mrp": 35, "list_price": 30, "cp_list_price": 20}
        box = {"mixpanelData": prices, "packSizes": "15 tablets", "isSkuInStock": True}
        state = {"drugPageReducer": {"staticData": {"sku": sku}, "dynamicData": {"priceBox": box}}}
        html = "<script>window.__INITIAL_STATE__ = " + json.dumps(state) + ";</script>"
        self.assertEqual(_refresh_state_offer(html, URL)["sale_price"], 30)

    def test_current_netmeds_price_panel_checks_exact_id(self):
        sku = {"uid": "74467", "name": NAME}
        price = {"marked": {"min": 35, "max": 35, "currency_code": "INR"},
                 "effective": {"min": 30, "max": 30, "currency_code": "INR"}}
        meta = {"product_name": NAME, "sellable": True, "price": price}
        state = {"productDetailsPage": {"product": sku, "product_meta": meta}}
        html = "<script>window.__INITIAL_STATE__ = " + json.dumps(state) + ";</script>"
        url = "https://www.netmeds.com/product/dolo-74467"
        self.assertEqual(_refresh_state_offer(html, url)["sale_price"], 30)
        self.assertIsNone(_refresh_state_offer(html, url + "0"))

    def test_redirect_and_throttle_do_not_follow_or_retry(self):
        fetcher = PdpFetcher()
        for status in (301, 403, 429):
            with patch("scrapers.pdp_fetch.requests.get", return_value=SimpleNamespace(status_code=status)) as request:
                self.assertIsNone(fetcher.fetch_for_refresh("1mg", URL, {}))
                request.assert_called_once()
                self.assertFalse(request.call_args.kwargs["allow_redirects"])


class DirectRefreshTests(unittest.TestCase):
    def setUp(self):
        self.sync = ScrapeAndSync.__new__(ScrapeAndSync)
        self.sync.client = mongomock.MongoClient()
        self.sync.db = self.sync.client.MEDSAVE
        self.sync.prices_col = self.sync.db.prices
        self.sync.medicines_col = self.sync.db.medicines
        self.med_id = ObjectId()
        self.sync.medicines_col.insert_one({"_id": self.med_id, "name": QUERY, "salt": "Paracetamol (650mg)"})
        self.sync.engine = UnifiedSearchEngine.__new__(UnifiedSearchEngine)
        self.sync.engine._platform_stats = {}
        self.sync.engine.scrapers = []
        self.sync.engine.search_selected_async = AsyncMock(return_value=[])
        self.sync.engine.search_all_async = AsyncMock(return_value=[])
        self.sync.pdp_fetcher = SimpleNamespace(fetch_for_refresh=Mock(), fetch=Mock(return_value=None))
        self.sync._write_prices_atomic = Mock()

    def add_platform(self, platform, domain, **fields):
        self.sync.engine.scrapers.append(SimpleNamespace(platform_name=platform))
        row = {"medicine_id": self.med_id, "platform": platform, "name": NAME,
               "url": f"https://{domain}/product-74467", "pack_size": "15 tablets",
               "sale_price": 29, "mrp": 35, "scraped_at": datetime.utcnow()}
        row.update(fields)
        self.sync.prices_col.insert_one(row)
        return row

    def price_row(self, platform, url, previous):
        return {**previous, "sale_price": 30, "mrp": 35, "in_stock": True}

    def test_all_platforms_use_saved_urls_without_search(self):
        for domain, platform in self.sync._HOST_PLATFORM.items():
            if platform not in {s.platform_name for s in self.sync.engine.scrapers}:
                self.add_platform(platform, domain)
        self.sync.pdp_fetcher.fetch_for_refresh.side_effect = self.price_row
        results, attempted = asyncio.run(self.sync._refresh_known_prices(QUERY, self.med_id))
        self.assertEqual(len(results), 8)
        self.assertEqual(len(attempted), 8)
        self.assertEqual(self.sync.pdp_fetcher.fetch_for_refresh.call_count, 8)

    def test_mismatch_and_weekly_search(self):
        self.add_platform("1mg", "www.1mg.com")
        self.add_platform("apollo", "www.apollopharmacy.in", last_search_at=datetime.utcnow() - timedelta(days=8))
        self.add_platform("medplus", "medplusmart.com.evil.example")
        self.sync.pdp_fetcher.fetch_for_refresh.side_effect = lambda *args: {**args[2], "pack_size": "10 tablets"}
        matches, attempted = asyncio.run(self.sync._refresh_known_prices(QUERY, self.med_id))
        self.assertEqual(matches, [])
        self.assertEqual(attempted, {"1mg"})

    def test_partial_refresh_uses_search_and_preserves_unconfirmed_price(self):
        self.add_platform("1mg", "www.1mg.com")
        self.add_platform("apollo", "www.apollopharmacy.in")
        self.sync.pdp_fetcher.fetch_for_refresh.side_effect = lambda p, u, previous: self.price_row(p, u, previous) if p == "1mg" else None
        self.assertTrue(asyncio.run(self.sync._process_medicine(QUERY, self.med_id, allow_substitute_discovery=False)))
        first_search = self.sync.engine.search_selected_async.await_args_list[0]
        self.assertEqual([s.platform_name for s in first_search.args[1]], ["apollo"])
        self.sync.engine.search_all_async.assert_not_awaited()
        self.sync.pdp_fetcher.fetch.assert_not_called()
        self.assertEqual(self.sync._write_prices_atomic.call_args.kwargs["checked_platforms"], {"1mg"})
        saved = self.sync._write_prices_atomic.call_args.args[1]
        self.assertEqual(saved[0]["sale_price"], 30)
        self.assertLessEqual(saved[0]["last_search_at"].replace(tzinfo=None), saved[0]["scraped_at"])

    def test_scheduled_partial_refresh_keeps_unconfirmed_platform_out_of_delisting(self):
        self.add_platform("1mg", "www.1mg.com")
        self.add_platform("apollo", "www.apollopharmacy.in")
        self.sync.pdp_fetcher.fetch_for_refresh.side_effect = lambda p, u, row: self.price_row(p, u, row) if p == "1mg" else None
        with patch("db_queue.finalize_sync_atomic", return_value=(True, "")) as finalize:
            self.assertTrue(asyncio.run(self.sync._process_medicine(
                QUERY, self.med_id, run_id="test-run", allow_substitute_discovery=False)))
        self.assertIn("apollo", finalize.call_args.kwargs["dead_platforms"])
        entries = finalize.call_args.args[4]
        self.assertEqual([entry["platform"] for entry in entries], ["1mg"])

    def test_http_search_fallback(self):
        engine = self.sync.engine
        engine._config = {"per_platform_timeout_s": 10}
        scraper = SimpleNamespace(platform_name="apollo",
                                  search_http_async=AsyncMock(return_value=[{"name": QUERY, "platform": "apollo", "sale_price": 30}]),
                                  search_async=AsyncMock(return_value=[{"name": QUERY}]))
        asyncio.run(engine._search_platform(scraper, QUERY, http_first=True))
        scraper.search_async.assert_not_awaited()
        scraper.search_http_async.return_value = [{"name": "Different product"}]
        asyncio.run(engine._search_platform(scraper, QUERY, http_first=True))
        scraper.search_async.assert_awaited_once_with(QUERY)


if __name__ == "__main__":
    unittest.main()
