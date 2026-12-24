import asyncio
import logging
import re
import base64
from typing import List, Dict, Optional
from scrapers.config import SCRAPER_CONFIG
from scrapers.playwright_base import PlaywrightBaseScraper
from scrapers.interface import PharmacyScraper, clean_image_url, img_src_from_soup

logger = logging.getLogger(__name__)

_DOSAGE_STOPWORDS_RE = re.compile(
    r"\b(?:tablets?|tabs?|capsules?|caps?|syrups?|syps?|suspensions?|susp|"
    r"injections?|injs?|drops?|powders?|solutions?|soln|ointments?|creams?|"
    r"gels?|lotions?|inhalers?|rotacaps?|respules?|sachets?|strips?|packs?|"
    r"vials?|ampoules?|bottles?|tubes?|boxes?|of)\b",
    re.IGNORECASE,
)

_MODIFIER_WORDS_RE = re.compile(
    r"\b(?:duo|forte|plus|extra|advance|dt|md|sr|er|cr|mr|xl|xr|od|bd|ds|ls|cv|kid|junior|dry)\b",
    re.IGNORECASE,
)


class MedplusScraper(PlaywrightBaseScraper, PharmacyScraper):
    """
    MedPlus scraper using Playwright + Base64 search URLs, intercepting
    `mart-catalog-api/getProductSearchResults` JSON with DOM `.product-card` fallback.
    """

    BASE_URL = "https://www.medplusmart.com"
    API_MATCH = "getProductSearchResults"

    # Medplus renders product cards with class 'product-card'.
    PRODUCT_SELECTOR = '.product-card'

    @property
    def platform_name(self) -> str:
        return "medplus"

    def search_medicine(self, query: str) -> List[Dict]:
        return asyncio.run(self.search_async(query))

    async def search_async(self, query: str) -> List[Dict]:
        return await self.retry_search(lambda: self._search_once(query))

    async def search_http_async(self, query: str) -> List[Dict]:
        html = await self.get_public_search_html(self._build_search_url(query))
        return self._parse_html(html) if html else []

    @staticmethod
    def _build_query_variants(query: str) -> List[str]:
        """
        MedPlus search returns empty results when queries end with English dosage
        words (e.g. 'Tablet') or put strength before modifiers (e.g. 'Augmentin 625 Duo'
        vs 'AUGMENTIN DUO 625MG TAB'). Return up to 3 deduplicated variants.
        """
        raw = re.sub(r"\s+", " ", (query or "")).strip()
        if not raw:
            return []

        variants: List[str] = [raw]
        seen = {raw.lower()}

        stripped_dosage = re.sub(r"\s+", " ", _DOSAGE_STOPWORDS_RE.sub(" ", raw)).strip()
        if stripped_dosage and stripped_dosage.lower() not in seen:
            variants.append(stripped_dosage)
            seen.add(stripped_dosage.lower())

        base_source = stripped_dosage or raw
        stripped_mods = re.sub(r"\s+", " ", _MODIFIER_WORDS_RE.sub(" ", base_source)).strip()
        if stripped_mods and stripped_mods.lower() not in seen:
            variants.append(stripped_mods)

        return variants[:3]

    @classmethod
    def _build_search_url(cls, query: str) -> str:
        try:
            search_query = f"A::{query}"
            encoded_query = base64.b64encode(search_query.encode()).decode()
            return f"{cls.BASE_URL}/searchAll/{encoded_query}"
        except Exception as e:
            logger.error(f"Error encoding query: {e}")
            return f"{cls.BASE_URL}/searchProduct?productName={query.replace(' ', '+')}"

    @staticmethod
    def _slugify_product_url(base_url: str, product_name: str, product_id: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", (product_name or "").lower()).strip("-")
        pid = (product_id or "").strip().lower()
        if slug and pid:
            return f"{base_url}/product/{slug}_{pid}"
        return f"{base_url}/product/{pid}" if pid else base_url

    @staticmethod
    def _extract_dom_urls_by_pid(html: str, base_url: str) -> Dict[str, str]:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "lxml")
        by_pid: Dict[str, str] = {}
        for anchor in soup.select('a[href*="/product/"]'):
            href = (anchor.get("href") or "").strip()
            if not href:
                continue
            full_url = href if href.startswith("http") else f"{base_url}{href}"
            pid_match = re.search(r"_([a-z0-9-]+)(?:[?#].*)?$", href, re.IGNORECASE)
            if pid_match:
                by_pid[pid_match.group(1).upper()] = full_url
        return by_pid

    def _parse_api_products(
        self,
        products: List[Dict],
        dom_urls_by_pid: Optional[Dict[str, str]] = None,
    ) -> List[Dict]:
        """Parse MedPlus `getProductSearchResults` JSON products array."""
        dom_urls_by_pid = dom_urls_by_pid or {}
        standardized_results: List[Dict] = []
        seen_urls = set()

        for item in products:
            if not isinstance(item, dict):
                continue
            try:
                product_id = (item.get("productId") or "").strip()
                name = (item.get("productName") or "").strip()
                if not name or product_id == "FUZZY_RESULT":
                    continue

                product_url = dom_urls_by_pid.get(product_id.upper()) or self._slugify_product_url(
                    self.BASE_URL, name, product_id
                )
                if product_url in seen_urls:
                    continue
                seen_urls.add(product_url)

                mrp = float(item.get("mrpPrice") or 0.0)
                discounted = item.get("discountedPrice")
                sale_price = float(discounted) if discounted not in (None, "", 0, 0.0) else 0.0

                if sale_price <= 0 and mrp > 0:
                    discount_str = item.get("discountStr") or ""
                    pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%", discount_str)
                    if pct_match:
                        pct = float(pct_match.group(1))
                        sale_price = round(mrp * (1.0 - pct / 100.0), 2)
                    else:
                        sale_price = mrp

                if sale_price <= 0:
                    continue
                if mrp < sale_price:
                    mrp = sale_price

                attr = item.get("attribute") if isinstance(item.get("attribute"), dict) else {}
                pack_num = attr.get("packSize")
                audit_form = (attr.get("auditForm") or "").strip()
                pack_size = ""
                if pack_num not in (None, "", 0, 0.0):
                    try:
                        pack_f = float(pack_num)
                        pack_size = str(int(pack_f) if pack_f.is_integer() else pack_f)
                    except (TypeError, ValueError):
                        pack_size = str(pack_num).strip()
                    if pack_size and audit_form:
                        pack_size = f"{pack_size} {audit_form.title()}"

                res = self._standardize_result(
                    name=name,
                    url=product_url,
                    mrp=round(mrp, 2),
                    sale_price=round(sale_price, 2),
                    pack_size=pack_size,
                    manufacturer=(item.get("manufacturer") or "").strip(),
                    in_stock=bool(item.get("isInStock", True)),
                    image_url=clean_image_url(item.get("imageUrl") or ""),
                )

                composition = (item.get("compositionName") or "").strip()
                if composition and composition.lower() != "general":
                    res["composition"] = composition

                standardized_results.append(res)
            except (ValueError, TypeError, KeyError) as item_err:
                logger.debug(f"[{self.platform_name}] Error parsing MedPlus API item: {item_err}")
                continue

        return standardized_results

    def _parse_html(self, html: str) -> List[Dict]:
        """Parse MedPlus HTML `.product-card` DOM elements as fallback."""
        if not html:
            return []

        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, 'lxml')

        # Look for product cards
        cards = soup.select(self.PRODUCT_SELECTOR)
        if not cards:
            # Fallback to links if no cards
            cards = soup.select('a[href*="/product/"]')
        
        standardized_results = []
        seen_urls = set()
        
        for card in cards:
            try:
                # Find the product url from anchor tag
                link_tag = card if card.name == 'a' else card.select_one('a[href*="/product/"]')
                if not link_tag: continue
                product_url = link_tag.get('href')
                if not product_url: continue
                if not product_url.startswith('http'):
                    product_url = f"{self.BASE_URL}{product_url}"
                
                if product_url in seen_urls: continue
                seen_urls.add(product_url)
                
                # Check stock status
                card_text = card.get_text(separator=' | ', strip=True)
                in_stock = "Out of Stock" not in card_text
                
                # --- SMART NAME EXTRACTION ---
                # Get the product name (usually inside span or header, or inside link text)
                name = ""
                name_el = card.select_one('h6, h5, span[title]')
                if name_el:
                    name = name_el.get_text(strip=True)
                if not name:
                    # Fallback to parts of the card text
                    name_parts = card_text.split('|')
                    for part in name_parts:
                        part = part.strip()
                        if len(part) < 3: continue
                        # Ignore common manufacturer/action words
                        if part.isupper() and any(w in part for w in ['LIMITED', 'PVT', 'LTD', 'PHARMA', 'REMEDIES']):
                            continue
                        name = part
                        break
                if not name:
                    name = card_text[:60]
                
                # --- SMART PRICE EXTRACTION ---
                mrp = 0.0
                sale_price = 0.0
                
                # Strategy 1: Look for MRP label followed by price (robust to any intermediate characters)
                mrp_match = re.search(r'MRP\s*[^0-9\n]*\s*([\d,]+\.?\d*)', card_text, re.IGNORECASE)
                if mrp_match:
                    mrp = float(mrp_match.group(1).replace(',', ''))
                
                # Strategy 2: Look for discount rate to compute sale price (e.g. Save upto 16%)
                discount = 0.0
                discount_match = re.search(r'(?:Save\s+upto|Save)\s*[^0-9\n]*\s*(\d+)\s*%', card_text, re.IGNORECASE)
                if discount_match:
                    discount = float(discount_match.group(1))
                
                if mrp > 0:
                    if discount > 0:
                        sale_price = round(mrp * (1 - discount / 100.0), 2)
                    else:
                        sale_price = mrp
                
                # Strategy 3: Offer/Best price label
                if sale_price <= 0 or mrp <= 0:
                    sell_match = re.search(r'(?:Price|Offer|Best)\s*[^0-9\n]*\s*([\d,]+\.?\d*)', card_text, re.IGNORECASE)
                    if sell_match:
                        val = float(sell_match.group(1).replace(',', ''))
                        if sale_price <= 0: sale_price = val
                        if mrp <= 0: mrp = val
                
                # Strategy 4: Fallback to any rupee symbols
                if mrp <= 0 and sale_price <= 0:
                    rupee_matches = re.findall(r'[₹]\s*([\d,]+\.?\d*)', card_text)
                    if rupee_matches:
                        prices = [float(p.replace(',', '')) for p in rupee_matches]
                        if prices:
                            sale_price = min(prices)
                            mrp = max(prices)
                
                # Strategy 5: Last resort - find decimal numbers
                if mrp <= 0 and sale_price <= 0:
                    all_numbers = re.findall(r'(?<!\d)([\d]+\.[\d]{2})(?!\d)', card_text)
                    if all_numbers:
                        prices = [float(n) for n in all_numbers if float(n) < 500]
                        if prices:
                            sale_price = min(prices)
                            mrp = max(prices)
                
                if sale_price <= 0: continue
                if mrp < sale_price: mrp = sale_price
                
                # Parse manufacturer if present. Default "" (never the platform
                # name "Medplus") so a missing value doesn't masquerade as the
                # real maker and overwrite the detail JSON-LD value.
                manufacturer = ""
                mfg_el = card.select_one('p[class*="text-secondary"], p.text-muted')
                if mfg_el:
                    manufacturer = mfg_el.get_text(strip=True)
                
                standardized_results.append(self._standardize_result(
                    name=name, url=product_url, mrp=mrp, sale_price=sale_price,
                    pack_size="", manufacturer=manufacturer, in_stock=in_stock,
                    # Card thumbnail; "" when the tile carries no <img>, in which
                    # case the UI shows the MedPlus logo.
                    image_url=img_src_from_soup(card, self.BASE_URL)
                ))
            except Exception as item_err:
                logger.debug(f"Error parsing Medplus card item: {item_err}")
                continue
        return standardized_results

    async def _search_variant(self, page, variant_query: str) -> List[Dict]:
        url = self._build_search_url(variant_query)
        nav_timeout = SCRAPER_CONFIG["nav_timeout_ms"]
        xhr_timeout = min(SCRAPER_CONFIG["selector_timeout_ms"], 8000)

        api_payload = None
        nav_status = None
        logger.info(f"[{self.platform_name}] Navigating to {url}")
        try:
            async with page.expect_response(
                lambda r: self.API_MATCH in r.url and r.status == 200,
                timeout=xhr_timeout,
            ) as resp_info:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=nav_timeout)
                nav_status = resp.status if resp else None
            xhr_resp = await resp_info.value
            api_payload = await xhr_resp.json()
        except Exception as e:
            logger.debug(
                f"[{self.platform_name}] XHR wait ended for '{variant_query}' (status={nav_status}): {e}"
            )

        if nav_status == 403:
            logger.warning(f"[{self.platform_name}] Blocked with HTTP 403 at {url}")
            return []

        if isinstance(api_payload, dict):
            data_obj = api_payload.get("dataObject") or {}
            api_products = data_obj.get("products") or []
            if not api_products:
                # MedPlus API confirmed empty result for this variant; fail fast.
                return []
            try:
                await page.wait_for_selector(self.PRODUCT_SELECTOR, timeout=2500)
            except Exception:
                pass
            html = await page.content()
            dom_urls = self._extract_dom_urls_by_pid(html, self.BASE_URL)
            parsed = self._parse_api_products(api_products, dom_urls_by_pid=dom_urls)
            if parsed:
                return parsed
            return self._parse_html(html)

        # Fallback if XHR wasn't intercepted (e.g., SSR/cached page render)
        await self.wait_selector(page, self.PRODUCT_SELECTOR)
        try:
            html = await page.content()
        except Exception:
            return []
        if "Access Denied" in html and "errors.edgesuite.net" in html:
            logger.warning(
                f"[{self.platform_name}] Akamai Access Denied page detected for '{variant_query}'"
            )
            return []
        return self._parse_html(html)

    async def _search_once(self, query: str) -> List[Dict]:
        """Single-attempt Medplus fetch across normalized query variants."""
        variants = self._build_query_variants(query)
        if not variants:
            return []

        page = await self.get_page()
        try:
            for idx, variant in enumerate(variants):
                if idx > 0:
                    logger.info(f"[{self.platform_name}] Retrying with simplified query: '{variant}'")
                results = await self._search_variant(page, variant)
                if results:
                    return results
            return []
        finally:
            await page.close()

if __name__ == "__main__":
    import sys
    import json
    logging.basicConfig(level=logging.INFO)
    
    query = "Dolo 650" if len(sys.argv) == 1 else sys.argv[1]
    scraper = MedplusScraper()
    
    print(f"Testing Medplus Scraper with Base64 Logic for: '{query}'")
    results = scraper.search_medicine(query)
    print(f"Found {len(results)} results.")
    for r in results[:3]:
        print(json.dumps(r, indent=2))
