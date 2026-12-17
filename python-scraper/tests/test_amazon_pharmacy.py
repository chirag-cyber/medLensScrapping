import asyncio
import os
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

try:
    import playwright.async_api  # noqa: F401
except ImportError:
    _pw_mod = types.ModuleType("playwright")
    _pw_async = types.ModuleType("playwright.async_api")
    _pw_async.Browser = object
    _pw_async.BrowserContext = object
    _pw_async.Page = object
    _pw_async.Playwright = object
    _pw_async.async_playwright = None
    _pw_mod.async_api = _pw_async
    sys.modules.setdefault("playwright", _pw_mod)
    sys.modules.setdefault("playwright.async_api", _pw_async)

from scrapers.amazon_pharmacy import AmazonPharmacyScraper
from scrapers.apollo import ApolloScraper
from scrapers.onemg_search import OneMgSearchScraper


SAMPLE_HTML = """
<html><body>
  <div data-component-type="s-search-result">
    <a class="a-link-normal" href="/dp/B09XYZ1234">
      <h2><span>Shelcal-500 - Strip of 15 Tablets</span></h2>
    </a>
    <img class="s-image" src="https://m.media-amazon.com/images/I/shelcal.jpg" />
    <span class="a-price"><span class="a-offscreen">₹125.50</span></span>
    <span class="a-text-price"><span class="a-offscreen">₹144.30</span></span>
  </div>
  <div data-component-type="s-search-result">
    <a class="a-link-normal" href="/dp/B09OOS9999">
      <h2><span>Telma 40 - Strip of 15 Tablets</span></h2>
    </a>
    <span class="a-price"><span class="a-price-whole">199.</span></span>
    <span>Currently unavailable</span>
  </div>
</body></html>
"""


class TestAmazonPharmacyScraper(unittest.TestCase):
    def setUp(self):
        self.scraper = AmazonPharmacyScraper(delay=0)

    def tearDown(self):
        self.scraper.close()

    def test_build_search_query_avoids_duplicate_dosage_forms(self):
        self.assertEqual(self.scraper._build_search_query("Telma 40 Tablet"), "Telma 40 Tablet")
        self.assertEqual(self.scraper._build_search_query("Shelcal 500 Tablet"), "Shelcal 500 Tablet")
        self.assertEqual(self.scraper._build_search_query("permite cream 60gm"), "permite cream 60gm")
        self.assertEqual(self.scraper._build_search_query("Dolo 650"), "Dolo 650 tablet")
        self.assertEqual(
            self.scraper._build_search_query("Asthalin Rotacaps 200mcg"),
            "Asthalin Rotacaps 200mcg",
        )
        self.assertEqual(
            self.scraper._build_search_query("Foracort 0.5mg Respules"),
            "Foracort 0.5mg Respules",
        )
        self.assertEqual(
            self.scraper._build_search_query("Lantus Solostar 100IU/ml Pen"),
            "Lantus Solostar 100IU/ml Pen",
        )
        self.assertEqual(
            self.scraper._build_search_query("Clexane 40mg Prefilled Syringe"),
            "Clexane 40mg Prefilled Syringe",
        )
        self.assertEqual(self.scraper._build_search_query("Omnigel 50gm"), "Omnigel 50gm")
        self.assertEqual(self.scraper._build_search_query("Omnigel"), "Omnigel")
        self.assertEqual(
            self.scraper._build_search_url("Glycomet-GP 2 Tablet"),
            "https://www.amazon.in/s?k=Glycomet-GP+2+Tablet",
        )

    def test_parse_html_extracts_prices_url_pack_and_stock(self):
        results = self.scraper._parse_html(SAMPLE_HTML)
        self.assertEqual(len(results), 2)

        first = results[0]
        self.assertEqual(first["name"], "Shelcal-500 - Strip of 15 Tablets")
        self.assertEqual(first["url"], "https://www.amazon.in/dp/B09XYZ1234")
        self.assertEqual(first["sale_price"], 125.50)
        self.assertEqual(first["mrp"], 144.30)
        self.assertEqual(first["pack_size"], "Strip of 15")
        self.assertEqual(first["image_url"], "https://m.media-amazon.com/images/I/shelcal.jpg")
        self.assertTrue(first["in_stock"])

        second = results[1]
        self.assertEqual(second["sale_price"], 199.0)
        self.assertFalse(second["in_stock"])

    def test_http_503_clears_cookies_and_captcha_stops_without_bypass(self):
        resp_503 = MagicMock(status_code=503, text="Service Unavailable")
        resp_200 = MagicMock(status_code=200, text=SAMPLE_HTML)

        self.scraper.session.cookies.set("session-id", "poisoned")
        with patch.object(self.scraper.session, "get", side_effect=[resp_503, resp_200]), patch(
            "scrapers.amazon_pharmacy.time.sleep"
        ):
            results = self.scraper.search_medicine("Shelcal 500 Tablet")

        self.assertEqual(len(results), 2)
        self.assertEqual(len(self.scraper.session.cookies), 0)

        captcha_html = "<html><form action='/errors/validateCaptcha'>Type the characters you see</form></html>"
        resp_cap = MagicMock(status_code=200, text=captcha_html)
        with patch.object(self.scraper.session, "get", return_value=resp_cap), patch.object(
            self.scraper, "_fetch_html_playwright", new=AsyncMock(return_value=SAMPLE_HTML)
        ) as pw_mock:
            results_cap = asyncio.run(self.scraper.search_async("Telma 40 Tablet"))

        self.assertEqual(results_cap, [])
        pw_mock.assert_not_awaited()

    def test_async_falls_back_to_playwright_when_http_is_503_throttled(self):
        resp_503 = MagicMock(status_code=503, text="Service Unavailable")
        with patch.object(self.scraper.session, "get", return_value=resp_503), patch(
            "scrapers.amazon_pharmacy.time.sleep"
        ), patch.object(
            self.scraper, "_fetch_html_playwright", new=AsyncMock(return_value=SAMPLE_HTML)
        ) as pw_mock:
            results = asyncio.run(self.scraper.search_async("Telma 40 Tablet"))

        pw_mock.assert_awaited_once()
        self.assertEqual(len(results), 2)


class TestApolloAndOneMgAdapters(unittest.TestCase):
    def test_apollo_percent_encodes_query_and_returns_fast_on_empty_api(self):
        scraper = ApolloScraper(delay=0)
        fake_page = MagicMock()
        fake_page.close = AsyncMock()
        captured_urls = []

        async def fake_goto_and_wait(page, url, **kwargs):
            captured_urls.append(url)
            return {"data": {"productDetails": {"products": []}}}

        with patch.object(scraper, "get_page", new=AsyncMock(return_value=fake_page)), patch.object(
            scraper, "goto_and_wait", side_effect=fake_goto_and_wait
        ), patch.object(scraper, "wait_selector", new=AsyncMock()) as wait_mock:
            res = asyncio.run(scraper._search_once("Lantus Solostar 100IU/ml Pen"))
            res2 = asyncio.run(scraper._search_once("Vigamox 0.5% Eye Drops 5ml"))

        self.assertEqual(res, [])
        self.assertEqual(res2, [])
        self.assertEqual(
            captured_urls[0],
            "https://www.apollopharmacy.in/search-medicines/Lantus%20Solostar%20100IU%2Fml%20Pen",
        )
        self.assertEqual(
            captured_urls[1],
            "https://www.apollopharmacy.in/search-medicines/Vigamox%200.5%25%20Eye%20Drops%205ml",
        )
        wait_mock.assert_not_awaited()
        self.assertEqual(fake_page.close.await_count, 2)

    def test_apollo_parse_search_api_payload_stock_flags(self):
        scraper = ApolloScraper(delay=0)
        payload = {
            "data": {
                "productDetails": {
                    "products": [
                        {"name": "Med A", "urlKey": "med-a", "price": 100, "status": "In Stock"},
                        {"name": "Med B", "urlKey": "med-b", "price": 100, "status": "0"},
                        {"name": "Med C", "urlKey": "med-c", "price": 100, "status": 0},
                        {"name": "Med D", "urlKey": "med-d", "price": 100, "isInStock": False},
                        {"name": "Med E", "urlKey": "med-e", "price": 100, "inStock": False},
                        {"name": "Med F", "urlKey": "med-f", "price": 100, "outOfStock": True},
                        {"name": "Med G", "urlKey": "med-g", "price": 100, "stockStatus": "OUT_OF_STOCK"},
                    ]
                }
            }
        }
        parsed = scraper.parse_search_api_payload(payload)
        by_name = {r["name"]: r["in_stock"] for r in parsed}
        self.assertTrue(by_name["Med A"])
        for oos_name in ("Med B", "Med C", "Med D", "Med E", "Med F", "Med G"):
            self.assertFalse(by_name[oos_name], msg=f"{oos_name} should be out of stock")

    def test_onemg_build_query_variants_strips_expanded_forms(self):
        self.assertEqual(
            OneMgSearchScraper._build_query_variants("Asthalin Rotacaps 200mcg"),
            ["Asthalin Rotacaps 200mcg", "Asthalin 200mcg"],
        )
        self.assertEqual(
            OneMgSearchScraper._build_query_variants("Foracort 0.5mg Respules"),
            ["Foracort 0.5mg Respules", "Foracort 0.5mg"],
        )
        self.assertEqual(
            OneMgSearchScraper._build_query_variants("Lantus Solostar 100IU/ml Pen"),
            ["Lantus Solostar 100IU/ml Pen", "Lantus Solostar 100IU/ml"],
        )
        self.assertEqual(
            OneMgSearchScraper._build_query_variants("Clexane 40mg Prefilled Syringe"),
            ["Clexane 40mg Prefilled Syringe", "Clexane 40mg"],
        )
        self.assertEqual(
            OneMgSearchScraper._build_query_variants("Vigamox 0.5% Eye Drops 5ml"),
            ["Vigamox 0.5% Eye Drops 5ml", "Vigamox 0.5% 5ml"],
        )

    def test_onemg_has_brand_hit_enforces_numeric_strength_when_present(self):
        self.assertFalse(
            OneMgSearchScraper._has_brand_hit(
                "Mycept 500mg Tablet",
                [{"name": "Mycept 750mg Tablet", "pack_size": "strip of 10 tablets"}],
            )
        )
        self.assertTrue(
            OneMgSearchScraper._has_brand_hit(
                "Mycept 500mg Tablet",
                [{"name": "Mycept 500mg Tablet", "pack_size": "strip of 10 tablets"}],
            )
        )
        self.assertTrue(
            OneMgSearchScraper._has_brand_hit(
                "Pangraf 1mg Capsule",
                [{"name": "Pangraf 1.0 Capsule 10", "pack_size": ""}],
            )
        )
        self.assertFalse(
            OneMgSearchScraper._has_brand_hit(
                "Pangraf 1mg Capsule",
                [{"name": "Pangraf 0.5 Capsule 10's", "pack_size": ""}],
            )
        )
        self.assertFalse(
            OneMgSearchScraper._has_brand_hit(
                "Dolo 650 Tablet 15's",
                [{"name": "Dolo 500 Tablet 15's", "pack_size": ""}],
            )
        )
        self.assertTrue(
            OneMgSearchScraper._has_brand_hit(
                "Bena Lotion",
                [{"name": "Bena Lotion", "pack_size": "100 ml"}],
            )
        )


if __name__ == "__main__":
    unittest.main()
