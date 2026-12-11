import unittest
from unittest.mock import patch

from scrapers.medplus import MedplusScraper
from scrapers.truemeds import TruemedsScraper


class TestTruemedsScraper(unittest.TestCase):
    def setUp(self):
        self.scraper = TruemedsScraper(delay=0)

    def tearDown(self):
        self.scraper.close()

    def test_uses_search_suggestion_and_drops_legacy_elastic_search_type(self):
        captured_calls = []

        def fake_request_json(url, method="GET", params=None, json_body=None, extra_headers=None):
            captured_calls.append((url, dict(params or {})))
            return {
                "statusCode": 200,
                "responseData": {
                    "productList": [
                        {
                            "product": {
                                "productCode": "TM-TACR1-011691",
                                "skuName": "Dolo 650 Tablet 15",
                                "productUrlSuffix": "otc/dolo-650-mg-tablet-15-tm-tacr1-011691",
                                "mrp": 32.28,
                                "sellingPrice": 25.82,
                                "packForm": "Strip of 15 Units",
                                "manufacturerName": "Micro Labs Ltd",
                                "composition": "Paracetamol/acetaminophen (650 Mg)",
                                "available": True,
                                "is_oos": False,
                                "productImageUrlArray": [
                                    "https://assets.truemeds.in/Images/ProductImage/TM-TACR1-011691/1.png",
                                    "https://assets.truemeds.in/Images/ProductImage/TM-TACR1-011691/2.png",
                                ],
                            }
                        }
                    ]
                },
            }

        with patch.object(self.scraper, "request_json", side_effect=fake_request_json):
            results = self.scraper.search_medicine("Dolo 650 Tablet")

        self.assertEqual(len(captured_calls), 1)
        url, params = captured_calls[0]
        self.assertEqual(url, TruemedsScraper.SUGGESTION_API_URL)
        self.assertEqual(params["searchString"], "Dolo 650 Tablet")
        self.assertNotIn("elasticSearchType", params)

        self.assertEqual(len(results), 1)
        item = results[0]
        self.assertEqual(item["name"], "Dolo 650 Tablet 15")
        self.assertEqual(
            item["url"], "https://www.truemeds.in/otc/dolo-650-mg-tablet-15-tm-tacr1-011691"
        )
        self.assertEqual(item["mrp"], 32.28)
        self.assertEqual(item["sale_price"], 25.82)
        self.assertEqual(item["pack_size"], "Strip of 15 Units")
        self.assertEqual(item["manufacturer"], "Micro Labs Ltd")
        self.assertEqual(item["composition"], "Paracetamol/acetaminophen (650 Mg)")
        self.assertEqual(
            item["image_url"],
            "https://assets.truemeds.in/Images/ProductImage/TM-TACR1-011691/1.png",
        )
        self.assertTrue(item["in_stock"])

    def test_falls_back_to_getSearchResult_and_blocks_10k_catalog_dump(self):
        calls = []

        def fake_request_json(url, method="GET", params=None, json_body=None, extra_headers=None):
            calls.append(url)
            if url == TruemedsScraper.SUGGESTION_API_URL:
                return {"statusCode": 200, "responseData": {"productList": []}}
            return {
                "statusCode": 200,
                "responseData": {
                    "totalProducts": 10000,
                    "elasticProductDetails": [
                        {
                            "product": {
                                "productCode": "TM-GEEL1-001614",
                                "skuName": "Parasoft Moisturizing Shower Gel 100ml",
                                "mrp": 314.0,
                                "sellingPrice": 282.6,
                                "available": True,
                            }
                        }
                    ],
                },
            }

        with patch.object(self.scraper, "request_json", side_effect=fake_request_json):
            results = self.scraper.search_medicine("Dolo 650 Tablet")

        self.assertEqual(
            calls,
            [TruemedsScraper.SUGGESTION_API_URL, TruemedsScraper.API_URL],
        )
        self.assertEqual(results, [])

    def test_fallback_getSearchResult_accepts_focused_results_and_oos_flag(self):
        def fake_request_json(url, method="GET", params=None, json_body=None, extra_headers=None):
            if url == TruemedsScraper.SUGGESTION_API_URL:
                return {"statusCode": 200, "responseData": {"productList": []}}
            return {
                "statusCode": 200,
                "responseData": {
                    "totalProducts": 1,
                    "elasticProductDetails": [
                        {
                            "product": {
                                "productCode": "TM-TACR1-003781",
                                "skuName": "Augmentin 625 Duo Tablet 10",
                                "productUrlSuffix": "medicine/augmentin-625-duo-tablet-tm-tacr1-003781",
                                "mrp": 196.65,
                                "sellingPrice": 157.32,
                                "packForm": "Strip of 10 Units",
                                "available": True,
                                "is_oos": True,
                                "productImageUrl": "https://assets.truemeds.in/a.png,https://assets.truemeds.in/b.png",
                            }
                        }
                    ],
                },
            }

        with patch.object(self.scraper, "request_json", side_effect=fake_request_json):
            results = self.scraper.search_medicine("Augmentin 625 Duo Tablet")

        self.assertEqual(len(results), 1)
        self.assertFalse(results[0]["in_stock"])
        self.assertEqual(results[0]["image_url"], "https://assets.truemeds.in/a.png")


class TestMedplusScraper(unittest.TestCase):
    def setUp(self):
        self.scraper = MedplusScraper(delay=0)

    def tearDown(self):
        self.scraper.close()

    def test_query_variants_strip_dosage_and_modifiers(self):
        self.assertEqual(
            self.scraper._build_query_variants("Dolo 650 Tablet"),
            ["Dolo 650 Tablet", "Dolo 650"],
        )
        self.assertEqual(
            self.scraper._build_query_variants("Augmentin 625 Duo Tablet"),
            ["Augmentin 625 Duo Tablet", "Augmentin 625 Duo", "Augmentin 625"],
        )
        self.assertEqual(
            self.scraper._build_query_variants("permite cream 60gm"),
            ["permite cream 60gm", "permite 60gm"],
        )

    def test_parse_api_products_prefers_dom_url_and_computes_discount_price(self):
        api_products = [
            {
                "productId": "FUZZY_RESULT",
                "productName": None,
                "mrpPrice": 0.0,
            },
            {
                "productId": "DOLO0023",
                "productName": "DOLO 650MG TAB",
                "discountStr": "Save upto 15%",
                "mrpPrice": 32.28,
                "discountedPrice": None,
                "imageUrl": "https://static2.medplusmart.com/products/_0911cd7_/DOLO0023_S.jpg",
                "isInStock": True,
                "manufacturer": "MICRO LABS LIMITED",
                "compositionName": "Paracetamol 650 MG",
                "attribute": {"packSize": 15, "auditForm": "TABLETS"},
            },
        ]
        dom_urls = {
            "DOLO0023": "https://www.medplusmart.com/product/dolo-650mg-tab_dolo0023"
        }

        results = self.scraper._parse_api_products(api_products, dom_urls_by_pid=dom_urls)
        self.assertEqual(len(results), 1)
        item = results[0]
        self.assertEqual(item["name"], "DOLO 650MG TAB")
        self.assertEqual(
            item["url"], "https://www.medplusmart.com/product/dolo-650mg-tab_dolo0023"
        )
        self.assertEqual(item["mrp"], 32.28)
        self.assertEqual(item["sale_price"], 27.44)
        self.assertEqual(item["pack_size"], "15 Tablets")
        self.assertEqual(item["manufacturer"], "MICRO LABS LIMITED")
        self.assertEqual(item["composition"], "Paracetamol 650 MG")
        self.assertTrue(item["in_stock"])

    def test_parse_html_fallback_extracts_card_fields(self):
        html = """
        <div class="product-card">
            <a href="/product/pan-40mg-tab_pan-0002">
                <h6>PAN 40MG TAB</h6>
                <img src="/products/pan40.jpg" />
            </a>
            <p class="text-secondary">ALKEM LABORATORIES LTD</p>
            <span>MRP 257.05 (Save upto 15%)</span>
        </div>
        """
        results = self.scraper._parse_html(html)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["name"], "PAN 40MG TAB")
        self.assertEqual(results[0]["mrp"], 257.05)
        self.assertEqual(results[0]["sale_price"], 218.49)
        self.assertEqual(results[0]["manufacturer"], "ALKEM LABORATORIES LTD")
        self.assertEqual(results[0]["image_url"], "https://www.medplusmart.com/products/pan40.jpg")


if __name__ == "__main__":
    unittest.main()
