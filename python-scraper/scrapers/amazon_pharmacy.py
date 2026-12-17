import asyncio
import logging
import random
import re
import time
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote_plus, urljoin

import requests
from bs4 import BeautifulSoup

from scrapers.base import BaseScraper
from scrapers.interface import PharmacyScraper, img_src_from_soup, text_in_stock

logger = logging.getLogger(__name__)

_CHROME_UAS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
]

_HAS_FORM_RE = re.compile(
    r"\b(?:tablets?|tabs?|capsules?|caps?|syrups?|syps?|creams?|gels?|ointments?|"
    r"injections?|injs?|vials?|drops?|suspensions?|powders?|solutions?|solns?|"
    r"inhalers?|sprays?|lotions?|sachets?|rotacaps?|respules?|syringes?|pens?|"
    r"cartridges?|prefilled|pfs|gargles?|shampoos?|soaps?|oils?|pastes?|granules?|"
    r"balms?|washes?)\b"
    r"|[a-z]{3,}(?:gel|cream|ointment|balm|wash)\b"
    r"|\b\d+(?:\.\d+)?\s*(?:ml|l|gm)\b"
    r"|/\s*ml\b",
    re.IGNORECASE,
)


def _parse_price(text: str) -> float:
    """Parse an Amazon price string ('₹1,234.00', '1,234.', '45.50') to a float.

    Strips the currency symbol and thousands separators but PRESERVES the decimal
    point. The old code did .replace('.', ''), which turned a full-precision
    '1234.00' into '123400' — a 100x price inflation whenever Amazon rendered the
    whole rupee amount with its fraction in one span. A lone trailing dot (from
    Amazon's nested `a-price-decimal` span, e.g. '1,234.') is dropped."""
    if not text:
        return 0.0
    cleaned = re.sub(r'[^\d.]', '', text).rstrip('.')
    try:
        return float(cleaned) if cleaned else 0.0
    except ValueError:
        return 0.0


class AmazonPharmacyScraper(BaseScraper, PharmacyScraper):
    """
    Amazon Pharmacy automated scraper.
    Uses fast HTTP search first (with fail-fast 503 cookie reset rather than
    urllib3's 14s same-UA retry stall), falling back to shared Playwright
    Chromium on 503 throttling when running asynchronously.
    """

    BASE_URL = "https://www.amazon.in"

    def __init__(self, delay: float = 0):
        # Disable urllib3's same-header/same-cookie 503 exponential backoff
        # (2s+4s+8s = 14s/call -> >30s engine timeout) so 503s reset cookies & rotate fast.
        super().__init__(delay=delay, max_retries=0, timeout=12)
        self._ua = random.choice(_CHROME_UAS)

    @property
    def platform_name(self) -> str:
        return "amazon_pharmacy"

    @staticmethod
    def _build_search_query(query: str) -> str:
        clean = re.sub(r"\s+", " ", (query or "")).strip()
        if not clean:
            return ""
        if _HAS_FORM_RE.search(clean):
            return clean
        return f"{clean} tablet"

    @classmethod
    def _build_search_url(cls, query: str) -> str:
        search_query = cls._build_search_query(query)
        return f"{cls.BASE_URL}/s?k={quote_plus(search_query)}"

    @staticmethod
    def _is_captcha_page(html: str) -> bool:
        if not html:
            return False
        return "validateCaptcha" in html or "Type the characters you see" in html

    def _build_http_headers(self) -> Dict[str, str]:
        return {
            "User-Agent": self._ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate",
            "Referer": "https://www.amazon.in/",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-User": "?1",
        }

    def _fetch_html_http(self, url: str, query: str) -> Tuple[Optional[str], bool]:
        """Fetch Amazon search HTML via requests. Returns (html, blocked_by_captcha)."""
        for attempt in range(2):
            self._rate_limit()
            self._last_request_time = time.time()
            try:
                resp = self.session.get(
                    url, headers=self._build_http_headers(), timeout=self.timeout
                )
            except requests.exceptions.RequestException as e:
                logger.warning(f"[Amazon] Request error (attempt {attempt + 1}/2) for '{query}': {e}")
                self.session.cookies.clear()
                self._ua = random.choice(_CHROME_UAS)
                continue

            if resp.status_code == 200:
                if self._is_captcha_page(resp.text):
                    logger.warning(f"[Amazon] CAPTCHA challenge returned for '{query}'; aborting without bypass.")
                    return None, True
                return resp.text, False

            logger.warning(
                f"[Amazon] HTTP {resp.status_code} (attempt {attempt + 1}/2) for '{query}', resetting session..."
            )
            self.session.cookies.clear()
            self._ua = random.choice(_CHROME_UAS)
            if attempt == 0:
                time.sleep(random.uniform(0.4, 0.8))

        return None, False

    async def _fetch_html_playwright(self, url: str, query: str) -> Optional[str]:
        """Fallback fetch via shared Playwright browser when HTTP is 503-throttled."""
        try:
            from scrapers import browser_manager
            from scrapers.config import SCRAPER_CONFIG
        except Exception as e:
            logger.debug(f"[Amazon] Playwright unavailable for fallback: {e}")
            return None

        ctx = None
        page = None
        try:
            browser = await browser_manager.get_browser()
            ctx = await browser.new_context(
                user_agent=random.choice(_CHROME_UAS),
                viewport={"width": 1366, "height": 768},
                locale="en-IN",
            )
            page = await ctx.new_page()
            resp = await page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=SCRAPER_CONFIG.get("nav_timeout_ms", 20000),
            )
            status = resp.status if resp else None
            html = await page.content()
            if self._is_captcha_page(html):
                logger.warning(f"[Amazon] Playwright hit CAPTCHA for '{query}'; aborting without bypass.")
                return None
            if status and status >= 400:
                logger.warning(f"[Amazon] Playwright fallback HTTP {status} for '{query}'")
                return None
            return html
        except Exception as e:
            logger.warning(f"[Amazon] Playwright fallback failed for '{query}': {e}")
            return None
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception:
                    pass
            if ctx is not None:
                try:
                    await ctx.close()
                except Exception:
                    pass

    def _parse_html(self, html: str) -> List[Dict]:
        """Parse Amazon search result HTML into standardized product dicts."""
        if not html or self._is_captcha_page(html):
            return []

        soup = BeautifulSoup(html, 'lxml')
        results = soup.find_all('div', attrs={'data-component-type': 's-search-result'})

        standardized_results = []
        for item in results:
            name_tag = item.find('h2')
            if not name_tag:
                continue

            name = name_tag.get_text(strip=True)
            if not name:
                continue

            # Amazon now renders the title <h2> INSIDE the product <a> (the
            # anchor is the parent, not a child). Resolve the link whether it's
            # a child or parent of the h2, then fall back to the tile's first
            # product anchor.
            link_tag = name_tag.find('a') or name_tag.find_parent('a', class_='a-link-normal')
            if not (link_tag and link_tag.get('href')):
                link_tag = item.find('a', class_='a-link-normal', href=True)
            if not (link_tag and link_tag.get('href')):
                continue
            product_url = urljoin(self.BASE_URL, link_tag.get('href'))

            # Price: prefer the `a-offscreen` span, which always carries the
            # clean, layout-independent full price ('₹1,234.00'). Fall back to the
            # visible `a-price-whole` split-span only if offscreen is absent.
            price_span = item.find('span', class_='a-price')
            sale_price = 0.0
            if price_span:
                off = price_span.find('span', class_='a-offscreen')
                if off:
                    sale_price = _parse_price(off.get_text(strip=True))
                else:
                    whole = price_span.find('span', class_='a-price-whole')
                    if whole:
                        sale_price = _parse_price(whole.get_text(strip=True))
            if sale_price == 0.0:
                # Legacy layout: bare a-price-whole not wrapped in a-price.
                legacy = item.find('span', class_='a-price-whole')
                if legacy:
                    sale_price = _parse_price(legacy.get_text(strip=True))

            mrp = sale_price
            mrp_tag = item.find('span', class_='a-text-price')
            if mrp_tag:
                offscreen = mrp_tag.find('span', class_='a-offscreen')
                if offscreen:
                    parsed_mrp = _parse_price(offscreen.get_text(strip=True))
                    if parsed_mrp >= sale_price:
                        mrp = parsed_mrp

            if sale_price == 0:
                # No price available
                continue

            # Amazon usually doesn't show pack size distinct from name easily, so extract from name
            pack_size = ""
            pack_match = re.search(r'(?:strip|pack)\s+of\s+\d+|(\d+\s*(?:tablets|capsules|ml))', name, re.IGNORECASE)
            if pack_match:
                pack_size = pack_match.group(0).strip()

            standardized_results.append(self._standardize_result(
                name=name,
                url=product_url,
                mrp=mrp,
                sale_price=sale_price,
                pack_size=pack_size,
                # "Amazon Seller" is a marketplace label, not the real maker, and
                # can't be extracted from the search tile. Emit "" so it never
                # overwrites the true manufacturer from the detail JSON-LD.
                manufacturer="",
                # OOS listings show "Currently unavailable"/"Out of stock" in the
                # result tile; read the whole tile's text to detect it.
                in_stock=text_in_stock(item.get_text(" ", strip=True)),
                # `s-image` is Amazon's product thumbnail; scope to it so a Prime
                # or sponsored badge <img> in the tile can't win. Falls back to
                # the tile's first <img> when that class is absent.
                image_url=img_src_from_soup(
                    item.find('img', class_='s-image') or item, self.BASE_URL)
            ))

        return standardized_results

    async def search_async(self, query: str) -> List[Dict]:
        """Async search for Amazon Pharmacy with fast HTTP and Playwright 503 fallback."""
        clean_query = (query or "").strip()
        if not clean_query:
            return []

        url = self._build_search_url(clean_query)
        html, saw_captcha = await asyncio.to_thread(self._fetch_html_http, url, clean_query)
        if html:
            return self._parse_html(html)
        if saw_captcha:
            return []

        pw_html = await self._fetch_html_playwright(url, clean_query)
        if not pw_html:
            logger.error(f"[Amazon] Failed to fetch search page for query: {clean_query}")
            return []
        return self._parse_html(pw_html)

    def search_medicine(self, query: str) -> List[Dict]:
        """Search Amazon Pharmacy synchronously."""
        clean_query = (query or "").strip()
        if not clean_query:
            return []

        url = self._build_search_url(clean_query)
        html, _ = self._fetch_html_http(url, clean_query)
        if not html:
            logger.error(f"[Amazon] Failed to fetch search page for query: {clean_query}")
            return []
        return self._parse_html(html)

if __name__ == "__main__":
    import json
    import sys
    logging.basicConfig(level=logging.INFO)
    query = "Dolo 650" if len(sys.argv) == 1 else sys.argv[1]
    
    with AmazonPharmacyScraper(delay=1.0) as scraper:
        print(f"Searching Amazon for: {query}")
        results = scraper.search_medicine(query)
        print(f"Found {len(results)} results.")
        for r in results[:3]:
            print(json.dumps(r, indent=2))
