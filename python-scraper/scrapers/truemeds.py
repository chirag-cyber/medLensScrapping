import logging
import asyncio
from typing import List, Dict
from urllib.parse import quote_plus
from scrapers.base import BaseScraper
from scrapers.interface import PharmacyScraper, clean_image_url

logger = logging.getLogger(__name__)


class TruemedsScraper(BaseScraper, PharmacyScraper):
    """
    Truemeds scraper using the public search APIs on nal.tmmumbai.in.
    """

    BASE_URL = "https://www.truemeds.in"
    SUGGESTION_API_URL = "https://nal.tmmumbai.in/CustomerService/getSearchSuggestion"
    API_URL = "https://nal.tmmumbai.in/CustomerService/getSearchResult"

    def __init__(self, delay: float = 0):
        # Route through the resilient session (retry/backoff/pooling/rate-limit).
        super().__init__(delay=delay)

    @property
    def platform_name(self) -> str:
        return "truemeds"

    @staticmethod
    def _extract_image_url(master: Dict) -> str:
        """Pick the first valid image URL from Truemeds image array or CSV field."""
        arr = master.get("productImageUrlArray")
        if isinstance(arr, list):
            for candidate in arr:
                cleaned = clean_image_url(candidate)
                if cleaned:
                    return cleaned
        raw = master.get("productImageUrl")
        if isinstance(raw, str) and raw:
            first = raw.split(",")[0].strip()
            cleaned = clean_image_url(first)
            if cleaned:
                return cleaned
        return ""

    def _parse_products(self, products_list: List[Dict], query: str) -> List[Dict]:
        """Parse Truemeds product wrappers into standardized result dicts."""
        standardized_results: List[Dict] = []
        seen_keys = set()

        for item in products_list:
            # Per-item guard: a single malformed record must not sink the
            # whole platform's results.
            try:
                master = item.get("product", {}) if isinstance(item, dict) else {}
                if not isinstance(master, dict) or not master:
                    continue

                name = (master.get("skuName") or "").strip()
                if not name:
                    continue

                url_slug = (master.get("productUrlSuffix") or master.get("canonicalUrl") or "").strip()
                product_url = (
                    f"{self.BASE_URL}/{url_slug.lstrip('/')}"
                    if url_slug
                    else f"{self.BASE_URL}/search?q={quote_plus(query)}"
                )

                dedup_key = master.get("productCode") or product_url
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)

                mrp = float(master.get("mrp", 0) or 0)
                sale_price = float(master.get("sellingPrice", mrp) or mrp)
                if mrp <= 0 and sale_price <= 0:
                    continue

                # Real availability from the API: `available` is a bool and
                # `is_oos` explicitly flags out-of-stock SKUs.
                in_stock = bool(master.get("available", True)) and not bool(master.get("is_oos", False))

                res = self._standardize_result(
                    name=name,
                    url=product_url,
                    mrp=mrp,
                    sale_price=sale_price,
                    pack_size=master.get("packForm", "") or "",
                    # Real maker from the API when present; fall back to ""
                    # (never the platform name) so a missing value doesn't
                    # masquerade as the manufacturer.
                    manufacturer=master.get("manufacturerName") or "",
                    in_stock=in_stock,
                    image_url=self._extract_image_url(master),
                )

                # Add composition (salt) if available
                composition = master.get("composition") or master.get("saltComposition")
                if composition:
                    res["composition"] = composition

                standardized_results.append(res)
            except (ValueError, TypeError, KeyError) as e:
                logger.warning(f"[{self.platform_name}] Skipping malformed item: {e}")
                continue

        return standardized_results

    def search_medicine(self, query: str) -> List[Dict]:
        """Fetch search results directly from Truemeds search APIs."""
        clean_query = (query or "").strip()
        if not clean_query:
            return []

        params = {
            "searchString": clean_query,
            "warehouseId": "20",
        }
        headers = {
            "origin": "https://www.truemeds.in",
            "referer": "https://www.truemeds.in/",
        }

        try:
            logger.info(f"[{self.platform_name}] Fetching search suggestions for: {clean_query}")
            data = self.request_json(
                self.SUGGESTION_API_URL, method="GET", params=params, extra_headers=headers
            )
            if isinstance(data, dict):
                product_list = (data.get("responseData") or {}).get("productList") or []
                parsed = self._parse_products(product_list, clean_query)
                if parsed:
                    return parsed

            # Fallback to getSearchResult without legacy elasticSearchType=SKU_BRAND_SEARCH,
            # which triggers Truemeds' 10,000-item default catalog dump.
            logger.info(f"[{self.platform_name}] Falling back to getSearchResult for: {clean_query}")
            fallback = self.request_json(
                self.API_URL, method="GET", params=params, extra_headers=headers
            )
            if not isinstance(fallback, dict):
                return []

            response_data = fallback.get("responseData") or {}
            if (response_data.get("totalProducts") or 0) >= 5000:
                logger.warning(
                    f"[{self.platform_name}] Ignoring suspected catalog fallback dump "
                    f"(totalProducts={response_data.get('totalProducts')}) for: {clean_query}"
                )
                return []

            products_list = response_data.get("elasticProductDetails") or []
            return self._parse_products(products_list, clean_query)
        except Exception as e:
            logger.error(f"[{self.platform_name}] API Error: {e}")
            return []

    async def search_async(self, query: str) -> List[Dict]:
        """Async wrapper for the API call."""
        return await asyncio.to_thread(self.search_medicine, query)
