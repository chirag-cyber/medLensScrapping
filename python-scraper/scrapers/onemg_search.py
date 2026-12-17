import asyncio
import logging
import re
from typing import List, Dict, Optional
from urllib.parse import urlparse, parse_qs
from scrapers.playwright_base import PlaywrightBaseScraper
from scrapers.config import SCRAPER_CONFIG
from scrapers.interface import PharmacyScraper, text_in_stock, clean_image_url

logger = logging.getLogger(__name__)

_FORM_WORDS = frozenset({
    "tablet", "tablets", "tab", "tabs", "capsule", "capsules", "cap", "caps",
    "syrup", "syp", "drops", "drop", "cream", "gel", "ointment", "lotion",
    "injection", "inj", "vial", "powder", "solution", "soln", "suspension",
    "susp", "spray", "sachet", "sachets", "dry", "of", "for", "in",
    "rotacap", "rotacaps", "respule", "respules", "inhaler", "inhalers",
    "prefilled", "syringe", "syringes", "pen", "pens", "eye", "ear", "nasal",
})

class OneMgSearchScraper(PlaywrightBaseScraper, PharmacyScraper):
    """
    1mg search scraper using Playwright Locators (from verified GitHub script).
    Uses class*= partial matching which survives CSS hash changes.
    """

    BASE_URL = "https://www.1mg.com"
    SEARCH_API_URL = "https://www.1mg.com/pwa-dweb-api/api/v4/search/all"

    PRODUCT_SELECTOR = (
        '[class*="VerticalProductTile-module__container"], '
        '[class*="VerticalProductTile-module__styledContainer"], '
        '[class*="VerticalProductTile__container"]'
    )
    HEADER_SELECTOR = (
        '[class*="VerticalProductTile-module__header"], '
        '[class*="VerticalProductTile__header"]'
    )

    @property
    def platform_name(self) -> str:
        return "1mg"

    def search_medicine(self, query: str) -> List[Dict]:
        return asyncio.run(self.search_async(query))

    async def search_async(self, query: str) -> List[Dict]:
        return await self.retry_search(lambda: self._search_once(query))

    # Attribute order mirrors interface._IMG_ATTRS: `src` is read last because a
    # tile that has not scrolled into view yet holds a placeholder there while the
    # real URL sits in a data-* attribute.
    _IMG_ATTRS = ('data-src', 'data-original', 'data-lazy-src', 'src')

    async def _card_image(self, card) -> str:
        """Read the pack shot off a product tile, or "" when the tile has none.

        Locator-based rather than BeautifulSoup: this scraper never materialises
        the card HTML, so `img_src_from_soup` has nothing to parse. Returns "" on
        any locator failure — a missing image must never block a price result.
        """
        try:
            img = card.locator('img').first
            if await img.count() == 0:
                return ""
            for attr in self._IMG_ATTRS:
                cleaned = clean_image_url(await img.get_attribute(attr),
                                          self.BASE_URL)
                if cleaned:
                    return cleaned
            # srcset: "url 80w, url 320w" — take the largest declared width.
            srcset = await img.get_attribute('srcset') or ''
            best_url, best_w = "", -1.0
            for part in srcset.split(','):
                bits = part.strip().split()
                if not bits:
                    continue
                cleaned = clean_image_url(bits[0], self.BASE_URL)
                if not cleaned:
                    continue
                width = 0.0
                if len(bits) > 1:
                    try:
                        width = float(re.sub(r'[^\d.]', '', bits[1]) or 0)
                    except ValueError:
                        width = 0.0
                if width > best_w:
                    best_url, best_w = cleaned, width
            return best_url
        except Exception as e:
            logger.debug(f"[{self.platform_name}] image read failed: {e}")
            return ""

    @staticmethod
    def _parse_api_price(val) -> float:
        if val is None:
            return 0.0
        if isinstance(val, (int, float)):
            return float(val) if val > 0 else 0.0
        cleaned = re.sub(r"[^\d.]", "", str(val).replace(",", ""))
        try:
            num = float(cleaned)
            return num if num > 0 else 0.0
        except ValueError:
            return 0.0

    def parse_search_api_payload(self, payload: dict) -> List[Dict]:
        """Parse 1mg /api/v4/search/all JSON payload into standardized results."""
        if not isinstance(payload, dict):
            return []
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        raw_items = data.get("search_results") or []
        results: List[Dict] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "allopathy":
                continue
            name = (item.get("name") or "").strip()
            if not name:
                continue
            raw_url = (item.get("url") or item.get("slug") or "").strip()
            if not raw_url:
                continue
            link = raw_url if raw_url.startswith("http") else f"{self.BASE_URL}{raw_url if raw_url.startswith('/') else '/' + raw_url}"

            prices = item.get("prices") if isinstance(item.get("prices"), dict) else {}
            mrp = self._parse_api_price(prices.get("mrp") if prices else item.get("mrp"))
            sale_price = self._parse_api_price(
                prices.get("discounted_price") if prices else item.get("discounted_price")
            )
            if sale_price <= 0 and mrp > 0:
                sale_price = mrp
            if mrp <= 0 and sale_price > 0:
                mrp = sale_price
            if sale_price <= 0:
                continue

            if "available" in item and item["available"] is not None:
                in_stock = bool(item["available"])
            else:
                na_tag = item.get("not_available_tag") or {}
                in_stock = not bool(isinstance(na_tag, dict) and na_tag.get("text"))

            pack_size = (item.get("label") or "").strip()
            manufacturer = (item.get("manufacturer_name") or "").strip()
            image_url = (item.get("image") or "").strip()

            results.append(self._standardize_result(
                name=name,
                url=link,
                mrp=mrp,
                sale_price=sale_price,
                pack_size=pack_size,
                manufacturer=manufacturer,
                in_stock=in_stock,
                image_url=image_url,
            ))
        return results

    @staticmethod
    def _url_matches_query(response_url: str, query: str) -> bool:
        """
        Verify a captured /api/v4/search/all response actually corresponds to
        `query` via its `q=` query param, rejecting unrelated widget/trending calls.
        """
        try:
            parsed = urlparse(response_url)
            if "/api/v4/search/all" not in parsed.path:
                return False
            qs = parse_qs(parsed.query)
            raw_q = (qs.get("q") or [""])[0]
            q_norm = " ".join(re.sub(r'[-/+]+', ' ', raw_q.lower()).split())
            exp_norm = " ".join(re.sub(r'[-/+]+', ' ', (query or "").lower()).split())
            if not q_norm or not exp_norm:
                return False
            if q_norm == exp_norm:
                return True
            q_tokens = set(q_norm.split())
            exp_tokens = set(exp_norm.split())
            return bool(exp_tokens) and len(q_tokens & exp_tokens) / len(exp_tokens) >= 0.8
        except Exception:
            return False

    @staticmethod
    def _build_query_variants(query: str) -> List[str]:
        """Build ordered query variants: exact query first, then form/filler-stripped fallback."""
        clean_q = " ".join((query or "").split()).strip()
        if not clean_q:
            return []
        variants = [clean_q]
        tokens = clean_q.split()
        stripped = [t for t in tokens if t.lower().strip(".,()") not in _FORM_WORDS]
        if len(stripped) >= 2 and " ".join(stripped).lower() != clean_q.lower():
            variants.append(" ".join(stripped))
        elif len(tokens) > 2:
            no_tail = list(tokens)
            while len(no_tail) > 2 and no_tail[-1].lower().strip(".,()") in _FORM_WORDS:
                no_tail.pop()
            cand = " ".join(no_tail)
            if cand.lower() != clean_q.lower():
                variants.append(cand)
        return variants

    @staticmethod
    def _extract_strength_numbers(text: str) -> List[float]:
        """Extract explicit numeric strengths after stripping pack-count phrases."""
        cleaned = re.sub(
            r'\b(?:strip|bottle|pack|box|tube|jar|vial|sachet|blister)s?\s+of\s+\d+(?:\.\d+)?\b',
            ' ', (text or "").lower(),
        )
        cleaned = re.sub(r"\b\d+\s*'s\b|\b\d+s\b", " ", cleaned)
        nums: List[float] = []
        for m in re.findall(r'(?<![a-z])\d+(?:\.\d+)?', cleaned):
            try:
                nums.append(float(m))
            except ValueError:
                continue
        return nums

    @classmethod
    def _has_brand_hit(cls, query: str, results: List[Dict]) -> bool:
        """True when at least one parsed result matches brand (and query strength if present)."""
        if not results:
            return False
        tokens = [
            t.lower() for t in re.split(r'[\s\-/+]+', (query or ""))
            if len(t) >= 3 and any(ch.isalpha() for ch in t) and t.lower() not in _FORM_WORDS
        ]
        if not tokens:
            return True
        brand = tokens[0]
        brand_re = re.compile(rf'(?<![a-z0-9]){re.escape(brand)}(?![a-z0-9])')
        query_nums = cls._extract_strength_numbers(query)

        for r in results:
            name_low = (r.get("name") or "").lower()
            if not brand_re.search(name_low):
                continue
            if not query_nums:
                return True
            cand_text = f"{name_low} {(r.get('pack_size') or '').lower()}"
            cand_nums = cls._extract_strength_numbers(cand_text)
            if any(abs(qn - cn) < 1e-6 for qn in query_nums for cn in cand_nums):
                return True
        return False

    def _fetch_search_api_http_sync(self, query: str) -> Optional[List[Dict]]:
        """Direct HTTP call to 1mg /pwa-dweb-api/api/v4/search/all; None signals blocked/error."""
        import requests

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Referer": f"{self.BASE_URL}/",
        }
        params = {
            "q": query,
            "city": "Gurgaon",
            "page_number": 0,
            "per_page": 20,
            "types": "sku,allopathy",
            "sort": "relevance",
            "fetch_eta": "true",
            "is_city_serviceable": "true",
        }
        try:
            resp = requests.get(self.SEARCH_API_URL, params=params, headers=headers, timeout=10)
            if resp.status_code != 200:
                logger.debug(f"[{self.platform_name}] HTTP API returned {resp.status_code} for {query!r}")
                return None
            payload = resp.json()
            if not isinstance(payload, dict):
                return None
            return self.parse_search_api_payload(payload)
        except Exception as e:
            logger.debug(f"[{self.platform_name}] HTTP API error for {query!r}: {e}")
            return None

    async def _search_once(self, query: str) -> List[Dict]:
        variants = self._build_query_variants(query) or [query]
        fallback_http_results: List[Dict] = []
        http_worked = False

        # Fast-path: direct 1mg search JSON API (no Chromium boot); automatically retries
        # form-stripped variant when exact query returns trending fallback results.
        for variant in variants:
            api_results = await asyncio.to_thread(self._fetch_search_api_http_sync, variant)
            if api_results is None:
                http_worked = False
                break
            http_worked = True
            if not fallback_http_results and api_results:
                fallback_http_results = api_results
            if self._has_brand_hit(variant, api_results):
                logger.info(
                    f"[{self.platform_name}] Parsed {len(api_results)} results from HTTP search API (query={variant!r})."
                )
                return api_results

        if http_worked and fallback_http_results:
            return fallback_http_results

        url = f"{self.BASE_URL}/search/all?name={query.replace(' ', '+')}"

        page = await self.get_page()
        api_payloads: List[dict] = []

        async def _capture_search_api(response):
            try:
                if response.status == 200 and self._url_matches_query(response.url, query):
                    data = await response.json()
                    if isinstance(data, dict):
                        api_payloads.append(data)
            except Exception:
                pass

        try:
            page.on("response", _capture_search_api)
            logger.info(f"[{self.platform_name}] Navigating to {url}")

            nav_timeout = SCRAPER_CONFIG["nav_timeout_ms"]
            sel_timeout = SCRAPER_CONFIG["selector_timeout_ms"]
            nav_done = False

            try:
                async with page.expect_response(
                    lambda r: r.status == 200 and self._url_matches_query(r.url, query),
                    timeout=sel_timeout,
                ) as resp_info:
                    await page.goto(url, wait_until="domcontentloaded", timeout=nav_timeout)
                    nav_done = True
                resp = await resp_info.value
                payload = await resp.json()
                if isinstance(payload, dict):
                    api_results = self.parse_search_api_payload(payload)
                    if api_results:
                        logger.info(f"[{self.platform_name}] Parsed {len(api_results)} results from search API.")
                        return api_results
            except Exception as e:
                if not nav_done:
                    raise
                logger.debug(f"[{self.platform_name}] Matched search API XHR not captured ({e}); checking DOM fallback.")
                await self.wait_selector(page, self.PRODUCT_SELECTOR)

            for payload in api_payloads:
                api_results = self.parse_search_api_payload(payload)
                if api_results:
                    logger.info(f"[{self.platform_name}] Parsed {len(api_results)} results from search API.")
                    return api_results

            # Fallback to DOM tiles (supports dweb/2.0.3 CSS modules and legacy classes)
            cards = await page.locator(self.PRODUCT_SELECTOR).all()
            logger.info(f"[{self.platform_name}] Found {len(cards)} product tiles.")

            standardized_results = []
            for card in cards:
                try:
                    # --- Name ---
                    name_el = card.locator(self.HEADER_SELECTOR).first
                    name = ""
                    if await name_el.count() > 0:
                        name = (await name_el.inner_text()).strip()
                    if not name:
                        continue

                    # --- URL ---
                    link = ""
                    parent_a = name_el.locator("xpath=ancestor::a").first
                    if await parent_a.count() > 0:
                        href = await parent_a.get_attribute("href")
                        if href:
                            link = href if href.startswith("http") else f"{self.BASE_URL}{href}"
                    if not link:
                        inner_a = card.locator("a[href]").first
                        if await inner_a.count() > 0:
                            href = await inner_a.get_attribute("href")
                            if href:
                                link = href if href.startswith("http") else f"{self.BASE_URL}{href}"
                    if not link:
                        continue

                    # --- Selling Price (Discounted Price) ---
                    selling_price = 0.0
                    sell_el = card.locator("text=Discounted Price").first
                    if await sell_el.count() > 0:
                        parent = sell_el.locator("xpath=..").first
                        txt = (await parent.inner_text()).strip()
                        price_match = re.search(r'[\u20b9₹]?\s*([\d,.]+)', txt)
                        if price_match:
                            selling_price = float(price_match.group(1).replace(',', ''))

                    # --- MRP (Original Price) ---
                    mrp = 0.0
                    orig_el = card.locator("text=Original Price").first
                    if await orig_el.count() > 0:
                        parent = orig_el.locator("xpath=..").first
                        txt = (await parent.inner_text()).strip()
                        price_match = re.search(r'[\u20b9₹]?\s*([\d,.]+)', txt)
                        if price_match:
                            mrp = float(price_match.group(1).replace(',', ''))

                    # A tile with no "Discounted Price" label is sold at full MRP
                    # (no discount) — 1mg only renders that label when a discount
                    # exists. Fall back to Original Price as the sale price instead
                    # of dropping the product, otherwise every no-discount medicine
                    # (e.g. Pactol 650) silently vanishes from results.
                    if selling_price <= 0 and mrp > 0:
                        selling_price = mrp

                    if selling_price <= 0:
                        continue
                    if mrp <= 0 or mrp < selling_price:
                        mrp = selling_price

                    # --- Pack Size ---
                    card_text = await card.inner_text()
                    pack_size = ""
                    pack_match = re.search(
                        r'(?:strip|bottle|pack|box|tube|jar|vial|sachet|blister)\s+of\s+\d+(?:\.\d+)?\s*\w+|(\d+(?:\.\d+)?\s*(?:tablets?|capsules?|caps?|tabs?|ml|gm|g|sachets?|units?))(?:\s+in\s+(?:strip|bottle|pack))?',
                        card_text, re.IGNORECASE
                    )
                    if pack_match:
                        pack_size = pack_match.group().strip()
                    else:
                        pack_match2 = re.search(r'of \d+\s*\w+', card_text, re.IGNORECASE)
                        if pack_match2:
                            pack_size = pack_match2.group().strip()

                    standardized_results.append(self._standardize_result(
                        name=name,
                        url=link,
                        mrp=mrp,
                        sale_price=selling_price,
                        pack_size=pack_size,
                        manufacturer="",
                        # OOS tiles carry a "Notify Me"/"Out of Stock" banner in the
                        # same card text already read above for the pack size.
                        in_stock=text_in_stock(card_text),
                        image_url=await self._card_image(card)
                    ))

                except Exception as e:
                    logger.debug(f"[{self.platform_name}] Card parse error: {e}")
                    continue

            return standardized_results

        finally:
            try:
                page.remove_listener("response", _capture_search_api)
            except Exception:
                pass
            await page.close()


if __name__ == "__main__":
    import sys
    import json
    logging.basicConfig(level=logging.INFO)

    query = "Dolo 650" if len(sys.argv) == 1 else sys.argv[1]
    scraper = OneMgSearchScraper()

    print(f"Testing 1mg Scraper for: '{query}'")
    results = scraper.search_medicine(query)
    print(f"Found {len(results)} results.")
    for r in results[:5]:
        print(json.dumps(r, indent=2))
