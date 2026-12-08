import asyncio
import logging
import re
from typing import List, Dict, Tuple
from scrapers.playwright_base import PlaywrightBaseScraper
from scrapers.interface import PharmacyScraper, text_in_stock, img_src_from_soup

logger = logging.getLogger(__name__)

_APOLLO_SKIP_EXACT = {"add", "rx", "tube", "bottle", "strip", "box", "jar", "coupons", "bestseller", "out of stock", "notify me", "sold out"}
_APOLLO_PACK_ONLY_RE = re.compile(
    r'^\d+(?:\.\d+)?\s*(?:tablet|tab|capsule|cap|ml|l|gm|g|mg|sachet|vial|drop|cream|gel|ointment|syrup|solution|suspension|powder|spray|pc|piece)s?'
    r'(?:\s+(?:tablet|tab|capsule|cap|cream|gel|ointment|syrup|solution|suspension|powder|spray|bottle|tube|strip|pack|sachet)s?)?$',
    re.IGNORECASE,
)


class ApolloScraper(PlaywrightBaseScraper, PharmacyScraper):
    """
    Apollo Pharmacy scraper using Playwright to bypass WAF and parse DOM.
    """

    BASE_URL = "https://www.apollopharmacy.in"

    # Apollo renders results from an XHR; wait on the product links it produces.
    PRODUCT_SELECTOR = 'a[href*="/otc/"], a[href*="/medicine/"]'

    @property
    def platform_name(self) -> str:
        return "apollo"

    def search_medicine(self, query: str) -> List[Dict]:
        return asyncio.run(self.search_async(query))

    async def search_async(self, query: str) -> List[Dict]:
        return await self.retry_search(lambda: self._search_once(query))

    @staticmethod
    def extract_title(text_blocks: List[str], product_url: str = "") -> str:
        """Select the real medicine title from Apollo card strings, skipping UI badges and pure pack labels."""
        for t in text_blocks:
            low = t.lower().strip()
            if len(t) <= 4 or low in _APOLLO_SKIP_EXACT:
                continue
            if t.startswith(('₹', '(₹', '\u20b9', '(\u20b9')) or '•' in t:
                continue
            if re.match(r'^(?:extra|flat|get|save)\b.*(?:off|cashback|%)', low):
                continue
            if _APOLLO_PACK_ONLY_RE.match(low):
                continue
            return t
        if product_url:
            slug = product_url.rstrip('/').rsplit('/', 1)[-1]
            cleaned = re.sub(r'-[a-z0-9]{1,3}$', '', slug).replace('-', ' ').strip()
            if cleaned:
                return cleaned.title()
        return text_blocks[0] if text_blocks else ""

    @staticmethod
    def extract_prices(full_text: str) -> Tuple[float, float]:
        """
        Extract (mrp, sale_price) from an Apollo card text while filtering out
        per-unit rates (e.g. '₹2.50/tablet') and promo/savings figures ('Save ₹22').
        """
        if not full_text:
            return 0.0, 0.0

        # Remove per-unit prices (₹2.50/tab, ₹1.20 / capsule) and promotional amounts
        cleaned = re.sub(
            r'[\u20b9₹]\s*[\d,]+(?:\.\d+)?\s*(?:/|per)\s*'
            r'(?:tab(?:let)?s?|cap(?:sule)?s?|unit|ml|gm|g|strip|pc|piece|sachet|drop)s?\b',
            ' ', full_text, flags=re.IGNORECASE,
        )
        cleaned = re.sub(
            r'(?:(?:extra|get|flat|upto|up\s+to|win|earn)\s+)?'
            r'[\u20b9₹]\s*[\d,]+(?:\.\d+)?\s*(?:off|cashback|saved|savings)\b',
            ' ', cleaned, flags=re.IGNORECASE,
        )
        cleaned = re.sub(
            r'\b(?:save|saved|savings|extra|get|flat|upto|up\s+to|cashback|discount|orders?\s+above)\b'
            r'(?:\s+(?:of|rs\.?|on))?\s*[\u20b9₹]\s*[\d,]+(?:\.\d+)?',
            ' ', cleaned, flags=re.IGNORECASE,
        )

        mrp_explicit = 0.0
        mrp_match = re.search(
            r'\bMRP\b\s*:?\s*(?:rs\.?|[\u20b9₹])?\s*([\d,]+(?:\.\d+)?)',
            cleaned, flags=re.IGNORECASE,
        )
        if mrp_match:
            try:
                mrp_explicit = float(mrp_match.group(1).replace(',', ''))
            except ValueError:
                mrp_explicit = 0.0

        raw_prices = re.findall(r'[\u20b9₹]\s*([\d,]+(?:\.\d+)?)', cleaned)
        candidates = []
        for p in raw_prices:
            try:
                val = float(p.replace(',', ''))
                if val > 0:
                    candidates.append(val)
            except ValueError:
                continue

        if mrp_explicit > 0:
            plausible_sales = [
                p for p in candidates
                if p <= mrp_explicit and p >= mrp_explicit * 0.1
            ]
            # Prefer a strictly lower price than MRP if both discounted + MRP appear
            discounted = [p for p in plausible_sales if p < mrp_explicit]
            if discounted:
                return mrp_explicit, min(discounted)
            if plausible_sales:
                return mrp_explicit, min(plausible_sales)
            return mrp_explicit, mrp_explicit

        if not candidates:
            return 0.0, 0.0

        vals = sorted(set(candidates))
        if len(vals) >= 2 and vals[-1] > vals[0] * 10:
            realistic = [p for p in vals if p >= vals[-1] * 0.1]
            if realistic:
                vals = realistic

        if len(vals) >= 2:
            sale_price = vals[0]
            mrp_candidates = [p for p in vals if p <= sale_price * 10]
            mrp = mrp_candidates[-1] if mrp_candidates else vals[-1]
            return mrp, sale_price

        return vals[0], vals[0]

    async def _search_once(self, query: str) -> List[Dict]:
        url = f"{self.BASE_URL}/search-medicines/{query.replace(' ', '%20')}"

        page = await self.get_page()
        try:
            logger.info(f"[{self.platform_name}] Navigating to {url}")
            # Wait for the product links to render instead of networkidle+sleep.
            await self.goto_and_wait(page, url, wait_selector=self.PRODUCT_SELECTOR)
            html = await page.content()
        except Exception as e:
            logger.debug(f"[{self.platform_name}] Navigation timeout/error (ignoring): {e}")
            try:
                html = await page.content()
            except Exception:
                return []
        finally:
            await page.close()
            
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, 'lxml')
        
        # Apollo product cards — prefer single-product cards (must contain exactly 1 product link)
        # so an outer layout grid wrapper can never bleed prices from sibling cards.
        cards = []
        containers = soup.find_all('div', class_=lambda c: c and 'ProductCard' in c)
        for container in containers:
            links = container.find_all('a', href=lambda h: h and ('/otc/' in h or '/medicine/' in h))
            if len(links) == 1:
                cards.append(container)

        # Fallback: take each product link directly (wraps a single card cleanly on Apollo)
        if not cards:
            cards = soup.find_all('a', href=lambda h: h and ('/otc/' in h or '/medicine/' in h))
            
        seen_urls = set()
        standardized_results = []
        
        for card in cards:
            # Handle case where card is the link or contains the link
            link_tag = card if card.name == 'a' else card.find('a')
            if not link_tag:
                continue

            product_url = link_tag.get('href')
            if not product_url:
                continue
            if not product_url.startswith('http'):
                product_url = f"{self.BASE_URL}{product_url}"

            if product_url in seen_urls:
                continue
            seen_urls.add(product_url)

            # Text extraction
            text_blocks = [t.strip() for t in card.strings if t.strip()]
            if not text_blocks:
                continue

            name = self.extract_title(text_blocks, product_url)
            if not name:
                continue

            full_text = " ".join(text_blocks)

            # Find prices (Apollo uses ₹)
            mrp, sale_price = self.extract_prices(full_text)

            if sale_price <= 0:
                continue
            
            # Pack size
            pack_size = ""
            pack_match = re.search(r'\d+\s*(?:Tablet|Capsule|ml|gm)s?', full_text, re.IGNORECASE)
            if pack_match:
                pack_size = pack_match.group(0)
                
            standardized_results.append(self._standardize_result(
                name=name, url=product_url, mrp=mrp, sale_price=sale_price,
                # Apollo's search cards never expose the real maker — the field on
                # their page is Apollo's own listing label, not the manufacturer.
                # Emit "" so the true maker (from the 1mg/netmeds detail JSON-LD
                # `marketer.legalName`) is never overwritten by a platform name.
                # The platform itself is already recorded in the `platform` field.
                pack_size=pack_size, manufacturer="",
                # OOS tiles carry an "Out of Stock"/"Notify Me"/"Sold Out" label
                # in the card's own text (full_text is that card, already joined).
                in_stock=text_in_stock(full_text),
                # When `cards` fell back to bare <a> tags the anchor may still wrap
                # the thumbnail; when it doesn't, this returns "" and the UI shows
                # the Apollo logo rather than another pharmacy's photo.
                image_url=img_src_from_soup(card, self.BASE_URL)
            ))
            
        return standardized_results
