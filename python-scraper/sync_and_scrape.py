import os
import sys
import time
import json
import asyncio
from decimal import Decimal
import logging
import argparse
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
import re
from typing import Optional
from pymongo import MongoClient
from bson.objectid import ObjectId
from dotenv import load_dotenv

from search_engine import UnifiedSearchEngine, _extract_pack_spec, pick_best_per_platform
from medicine_identity import (
    parse_identity, is_same_medicine, brand_prefix, _salt_is_molecular, _normalize_salt_key,
    _units_compatible, _strip_composition_doses,
)

# Define state file path
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".sync-state-python.json")
# Moving checkpoint pointer, split OUT of STATE_FILE so the big frozen id list is
# not rewritten on every medicine (that was the O(N^2) disk churn). Only this tiny
# file is written during the crawl.
CURSOR_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".sync-cursor.json")
# How often to persist the cursor mid-crawl. The `finally` always writes the exact
# pointer; this bounds re-work to <= CHECKPOINT_EVERY items after a hard kill that
# skips `finally`.
CHECKPOINT_EVERY = 25

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)

# Load environment variables
load_dotenv()
MONGO_URL = os.getenv("MONGO_URL")

_INVOICE_COUNT_PACK = re.compile(r"\b(\d+)(TAB(?:S|LETS?)?|CAP(?:S|SULES?)?)\s*$", re.I)
_VENDOR_PACK_METADATA = re.compile(r"\b(\d+)\s*(?:tablet|capsule|unit)s?\b", re.I)
_TOPICAL_FORM = r"(?:cream|ointment|gel|lotion)"
_TOPICAL_GRAMS = re.compile(
    rf"(?P<label>\b{_TOPICAL_FORM}\s+|\b(?:tube|jar|tub)\s+of\s+)"
    rf"(?P<grams>\d+(?:\.\d+)?)\s*g(?:m)?\b(?=\s*$|\s+{_TOPICAL_FORM}\b)",
    re.I,
)
_WEIGHT_METADATA = re.compile(r"\b(\d+(?:\.\d+)?)\s*-?\s*g(?:m)?\b", re.I)
_PERCENTAGE = re.compile(r"(\d+(?:\.\d+)?)\s*%(?:\s*([wv])\s*/\s*([wv])\b)?", re.I)


_INVOICE_PACK = re.compile(
    r"(?:\b\d+\s*[*x×]\s*)?(?P<qty>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>ml|mi|gm|g|tab(?:let)?s?|cap(?:sule)?s?|pcs?)?",
    re.I,
)
_LIQUID_FORM = re.compile(r"\b(?:susp(?:ension)?|syrup|syp|spray|drops?)\b", re.I)
_GLUED_FORM = re.compile(r"(?<=PLUS)(SYP|SUSP|TAB|CAP)$", re.I)


def _vendor_invoice_query(query, invoice_name, packing):
    """Separate printed pack sizes from medicine strengths for vendor lookup."""
    query = _GLUED_FORM.sub(r" \1", query.strip())
    invoice = invoice_name or query
    topical = _vendor_topical_pack(invoice)
    if topical:
        query = _TOPICAL_GRAMS.sub(lambda match: match["label"], query).strip()
        return query, (float(topical["grams"]), "weight"), "g"

    count = _INVOICE_COUNT_PACK.search(invoice)
    if count:
        unit = "capsules" if count[2].lower().startswith("cap") else "tablets"
        # Remove the multiplier along with the count when present in the query.
        query_count = _INVOICE_COUNT_PACK.search(query)
        if query_count:
            query = re.sub(r"\b\d+\s*[*x×]\s*$", "", query[:query_count.start()]).strip()
        return query, (float(count[1]), "count"), unit

    # A leading multiplier or explicit volume/weight label is required when
    # inferring a pack from the title. In particular, 'TOFAVIR-5 TAB' is a dose.
    trailing = re.search(r"(?<=\s)((?:\d+\s*[*x×]\s*\d+(?:\.\d+)?\s*(?:[a-z]+)?|"
                         r"\d+(?:\.\d+)?\s*ml))\s*$", invoice, re.I)
    label = str(packing or "").strip()
    if not label and trailing and (re.search(r"[*x×]", trailing[1]) or _LIQUID_FORM.search(query)):
        label = trailing[1]
    pack = _INVOICE_PACK.fullmatch(label)
    if not pack:
        return query, None, ""
    qty = float(pack["qty"])
    unit = (pack["unit"] or "").lower()
    if unit == "mi" and _LIQUID_FORM.search(query):
        unit = "ml"
    if unit == "ml":
        spec, rendered = (qty, "volume"), "ml"
    elif unit in {"g", "gm"}:
        spec, rendered = (qty, "weight"), "g"
    elif not unit or unit.startswith(("tab", "cap")):
        spec = (qty, "count")
        form = _vendor_identity(query).form
        rendered = "capsules" if unit.startswith("cap") or form == "capsule" else (
            "tablets" if unit.startswith("tab") or form == "tablet" else "")
    else:
        return query, None, ""
    query = re.sub(r"\s+" + re.escape(label) + r"\s*$", "", query, flags=re.I)
    return query, spec, rendered


def _vendor_topical_pack(name):
    return _TOPICAL_GRAMS.search(name) if re.search(rf"\b{_TOPICAL_FORM}\b", name, re.I) else None


def _vendor_identity(name):
    pack = _vendor_topical_pack(name)
    if pack:
        name = (name[:pack.start()] + pack["label"] + name[pack.end():]).strip()
    return parse_identity(name)


def _vendor_pack(row):
    pack = re.sub(r"\(s\)", "s", row.get("pack_size") or "", flags=re.I)
    count = _VENDOR_PACK_METADATA.search(pack)
    if count:
        return float(count[1]), "count"
    weight = _WEIGHT_METADATA.search(pack)
    if weight:
        return float(weight[1]), "weight"
    title = row.get("name") or ""
    topical_pack = _vendor_topical_pack(title)
    return (float(topical_pack["grams"]), "weight") if topical_pack else _extract_pack_spec(pack) or _extract_pack_spec(title)


def _existing_vendor_pack_medicine(medicines, query, invoice_name, requested_pack):
    identity = _vendor_identity(query)
    prefix = brand_prefix(query)
    if not prefix:
        return None

    compatible = []
    for candidate in medicines.find(
        {"normalized_name": {"$regex": f"^{re.escape(prefix)}", "$options": "i"}}
    ):
        title = candidate.get("name") or candidate.get("normalized_name") or ""
        if not is_same_medicine(identity, _vendor_identity(title)):
            continue
        pack = _vendor_pack(candidate)
        if pack != requested_pack and (pack or candidate.get("pack_size")):
            continue
        if title.casefold() == invoice_name.casefold():
            return candidate
        compatible.append((pack == requested_pack, candidate))
    return max(compatible, key=lambda match: match[0])[1] if compatible else None


def _vendor_strength(query, rows):
    """Resolve omitted strength only when exact-brand listings agree independently."""
    wanted = _vendor_identity(query)
    evidence = {}
    for row in rows:
        actual = _vendor_identity(row.get("name") or "")
        if not wanted.brand_tokens or actual.brand_tokens != wanted.brand_tokens:
            continue
        if wanted.form and actual.form and wanted.form != actual.form:
            continue
        if not actual.strength or any(":" not in dose for dose in actual.strength):
            continue
        platform = row.get("platform")
        if platform:
            evidence.setdefault(tuple(sorted(actual.strength)), set()).add(platform)
    if len(evidence) != 1:
        return ""
    strengths, platforms = next(iter(evidence.items()))
    if len(platforms) < 2:
        return ""
    return "/".join(dose.replace(":", "") for dose in strengths)


class ScrapeAndSync:
    def __init__(self):
        if not MONGO_URL:
            logger.error("MONGO_URL not found in .env file.")
            sys.exit(1)
        
        self.client = MongoClient(MONGO_URL)
        self.db = self.client.get_database("MEDSAVE")
        self.medicines_col = self.db.get_collection("medicines")
        self.prices_col = self.db.get_collection("prices")
        # Append-only price snapshots over time. Separate from the existing
        # `history` collection (that is user browsing history) — this one records
        # a row whenever a platform's price changes, so trends survive the
        # delete-and-rewrite the live `prices` grid does each sync.
        self.history_col = self.db.get_collection("price_history")
        
        from detail_scraper import ClinicalDetailScraper
        from scrapers.pdp_fetch import PdpFetcher

        self.engine = UnifiedSearchEngine(delay=1.0)
        self.clinical_fetcher = ClinicalDetailScraper(delay=0.5)
        # Reuse stored product URLs for verified price-only refreshes.
        # A normal search remains the fallback and periodic discovery path.
        self.pdp_fetcher = PdpFetcher(delay=0.5)

        # Drift alarms from the most recent sync_all() run, as returned by
        # UnifiedSearchEngine.drift_alarm(): list of (name, severity, message).
        # An unattended caller (scheduled_runner) reads this after sync_all() so a
        # platform that went DEAD (0 hits / all queries) can raise the process exit
        # code — otherwise a fully broken scraper hides behind the working ones and
        # the scheduled run still reports success.
        self.last_drift_alarms = []

    def ensure_indexes(self):
        """Idempotently create the price_history index. Opt-in (run via
        --ensure-indexes), NOT auto-run on every sync — index creation is a
        privileged op the user gates. The price write path does NOT depend on
        this index (the change-diff reads the live `prices` rows, not history),
        so history logging works even before this is ever run; the index just
        makes trend/time-range reads fast later."""
        idx = self.history_col.create_index(
            [("medicine_id", 1), ("scraped_at", -1)],
            name="med_time_idx",
        )
        logger.info(f"Ensured price_history index: {idx}")
        return idx

    def load_state(self):
        if not os.path.exists(STATE_FILE):
            return None
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Error loading state file: {e}")
            return None

    def save_state(self, state):
        try:
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=2)
        except Exception as e:
            logger.error(f"Error saving state file: {e}")

    def load_cursor(self):
        """Read the tiny moving pointer {current_index, completed}. Split from
        STATE_FILE so the frozen id list is not rewritten every iteration."""
        if not os.path.exists(CURSOR_FILE):
            return None
        try:
            with open(CURSOR_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Error loading cursor file: {e}")
            return None

    def save_cursor(self, current_index: int, completed: bool = False):
        """Persist just the pointer — O(1) bytes, cheap to write often."""
        try:
            with open(CURSOR_FILE, "w", encoding="utf-8") as f:
                json.dump({"current_index": current_index, "completed": completed}, f)
        except Exception as e:
            logger.error(f"Error saving cursor file: {e}")

    def _normalize_salt(self, salt_string: str) -> str:
        """Extract primary salt name without dosages for fuzzy matching."""
        if not salt_string:
            return ""
        # Remove numbers, mg, ml, gm, mcg, iu, g, % and trailing DB prose markers
        clean = _strip_composition_doses(salt_string)
        clean = re.sub(r'\b(?:as\s+its\s+main|as\s+main)\b', '', clean, flags=re.IGNORECASE)
        # Remove parentheses and split by common separators (including '/')
        clean = clean.replace('(', '').replace(')', '').replace('+', ',').replace('/', ',').replace(' and ', ',')
        words = [w.strip().lower() for w in clean.split(',') if len(w.strip()) > 3]
        return " ".join(sorted(words))

    def _pick_valid_inline_composition(self, matches: list) -> str:
        """Pick the first valid molecular salt from inline search result compositions."""
        from detail_scraper import _sanitize_composition

        priority_platforms = ('truemeds', 'platinumrx', 'pharmeasy', 'medplus')
        ordered = []
        for plat in priority_platforms:
            ordered.extend(m for m in (matches or []) if (m.get('platform') or '').lower() == plat)
        for match in ordered:
            raw_comp = (match.get('composition') or '').strip()
            if not raw_comp:
                continue
            cleaned = _sanitize_composition(raw_comp)
            if cleaned and _salt_is_molecular(self._normalize_salt(cleaned)):
                return cleaned
        return ""

    def _vendor_salt_consensus(self, query, matches, clinical_info, clinical_platform, *, require_percentages=False):
        """Require independent, exact medicine evidence before updating shared clinical records."""
        from detail_scraper import _sanitize_composition
        identity = _vendor_identity(query)
        evidence = {}
        for match in matches:
            platform = str(match.get("platform") or "").lower()
            if not platform or not is_same_medicine(identity, _vendor_identity(match.get("name") or "")):
                continue
            composition = _sanitize_composition(str(match.get("composition") or ""))
            if composition and _salt_is_molecular(self._normalize_salt(composition)):
                evidence.setdefault(platform, composition)
            if platform == clinical_platform:
                detail = _sanitize_composition(str(clinical_info.get("composition") or ""))
                if detail and _salt_is_molecular(self._normalize_salt(detail)):
                    if platform in evidence and _normalize_salt_key(evidence[platform]) != _normalize_salt_key(detail):
                        return "", []
                    evidence[platform] = detail
        if len(evidence) < 2:
            return "", []
        salts = {_normalize_salt_key(value) for value in evidence.values()}
        if len(salts) != 1:
            return "", []
        # Compare explicitly listed ingredient strengths without dropping the
        # dosage basis. A source listing salts only cannot corroborate percentages.
        concentration_sources = {}
        ingredient_doses = {}
        for source, composition in evidence.items():
            complete = True
            for part in re.split(r"\s*(?:[+,]|\band\b)\s*", composition, flags=re.I):
                percentages = list(_PERCENTAGE.finditer(part))
                ingredient = _normalize_salt_key(part)
                if len(percentages) != 1 or not ingredient:
                    complete = False
                    continue
                percent = percentages[0]
                dose = Decimal(percent[1])
                basis = "".join(percent.groups()[1:]).lower() if percent[2] else ""
                known_dose, known_basis = ingredient_doses.get(ingredient, (dose, ""))
                if known_dose != dose or (known_basis and basis and known_basis != basis):
                    return "", []
                ingredient_doses[ingredient] = (dose, known_basis or basis)
            if complete:
                concentration_sources[source] = composition
        if require_percentages and len(concentration_sources) < 2:
            return "", []
        if require_percentages:
            return next(iter(concentration_sources.values())), sorted(concentration_sources)
        return next(iter(concentration_sources.values() or evidence.values())), sorted(evidence)

    @staticmethod
    def _resolve_pack_size(clinical_info: dict, best_matches: list) -> str:
        """Resolve pack_size from clinical_info or highest-priority matched price row."""
        clinical_pack = str((clinical_info or {}).get('pack_size') or '').strip()
        if clinical_pack:
            return clinical_pack
        preferred_order = ('1mg', 'pharmeasy', 'truemeds', 'platinumrx', 'apollo', 'netmeds', 'medplus')
        for plat in preferred_order:
            for m in (best_matches or []):
                if (m.get('platform') or '').lower() == plat:
                    ps = str(m.get('pack_size') or '').strip()
                    if ps:
                        return ps
        for m in (best_matches or []):
            ps = str(m.get('pack_size') or '').strip()
            if ps:
                return ps
        return ""

    def _brand_bypass_tokens(self, text: str) -> set:
        """Tokenize brand/form words for Brand-match bypass (normalizing hyphens and plural forms)."""
        cleaned = re.sub(r'[-–—/]+', ' ', text or '')
        norm = self._normalize_salt(cleaned)
        tokens = set()
        for tok in norm.split():
            if tok.endswith('s') and len(tok) > 4:
                tokens.add(tok[:-1])
            else:
                tokens.add(tok)
        return tokens

    @staticmethod
    def _sanitize_prices(matches: list) -> list:
        """Validate/normalize scraped prices before they are written to the DB.

        Guards the failure modes that visibly corrupt the frontend price grid:
          * sale_price <= 0   -> drop the row (a zero price is not a real offer).
          * mrp < sale_price  -> lift mrp up to sale_price (kills fake/negative
                                 discounts; also fills an absent/zero mrp).
          * peer outliers     -> drop high (> 25x median) and low unit-vs-strip /
                                 promo (< median / 5) parse errors when >=3 peers
                                 have valid prices.
        Discount is recomputed here so it is always internally consistent.
        """
        clean = []
        for m in matches:
            try:
                sale = float(m.get('sale_price', 0) or 0)
                mrp = float(m.get('mrp', 0) or 0)
            except (TypeError, ValueError):
                logger.warning(
                    f"[{m.get('platform', '?')}] Dropping price with "
                    f"non-numeric value for {m.get('name', '?')!r}.")
                continue
            if sale <= 0:
                logger.warning(
                    f"[{m.get('platform', '?')}] Dropping non-positive "
                    f"sale_price ({sale}) for {m.get('name', '?')!r}.")
                continue
            if mrp < sale:
                mrp = sale  # no negative discount; also covers absent/zero mrp
            m['sale_price'] = sale
            m['mrp'] = mrp
            m['discount_percent'] = (
                round((mrp - sale) / mrp * 100, 2) if mrp > 0 else 0.0)
            clean.append(m)

        # Peer-outlier guard: only meaningful once several platforms priced the
        # same medicine (a stable median). Catches both high order-of-magnitude
        # mis-parses (> 25x median) and low unit-vs-strip / cashback mis-parses
        # (< median / 5), without touching legitimate pack-size variance.
        if len(clean) >= 3:
            sales = sorted(x['sale_price'] for x in clean)
            median = sales[len(sales) // 2]
            if median > 0:
                kept = []
                for m in clean:
                    sp = m['sale_price']
                    if sp > median * 25:
                        logger.warning(
                            f"[{m['platform']}] Dropping high outlier price "
                            f"{sp} (peer median {median}) for {m['name']!r}.")
                    elif sp < median / 5:
                        logger.warning(
                            f"[{m['platform']}] Dropping low unit/promo outlier price "
                            f"{sp} (peer median {median}) for {m['name']!r}.")
                    else:
                        kept.append(m)
                clean = kept
        return clean

    def _is_salt_match(self, salt1: str, salt2: str) -> bool:
        """Check if two normalized salt strings match using Jaccard similarity / subset logic."""
        if not salt1 or not salt2:
            return False
        w1 = set(salt1.split())
        w2 = set(salt2.split())
        # If one is a pure subset of the other, we consider it a match
        if w1.issubset(w2) or w2.issubset(w1):
            return True
            
        intersection = w1.intersection(w2)
        union = w1.union(w2)
        if not union:
            return False
            
        similarity = len(intersection) / len(union)
        return similarity >= 0.5  # 50% overlap is a good threshold for complex combinations

    async def _lookup_1mg_salt(self, candidate_name: str):
        """Fetch salt composition + 1mg URL for candidate_name.
        Returns (status, salt_str, url) where status is 'ok', 'empty', or 'error'.
        """
        try:
            results_1mg = await self.engine.search_1mg_async(candidate_name)
        except Exception as e:
            logger.warning(f"1mg lookup error for '{candidate_name}': {e}")
            return "error", "", ""

        if not results_1mg:
            return "empty", "", ""

        from search_engine import compute_relevance_score
        best_1mg_result = results_1mg[0]
        best_score = 0
        cand_lower = candidate_name.lower()
        for r in results_1mg:
            score = compute_relevance_score(cand_lower, r['name'].lower(), r.get('pack_size', '') or '')
            if score > best_score:
                best_score = score
                best_1mg_result = r

        candidate_1mg_url = best_1mg_result.get('url', '')
        candidate_clinical = await self.clinical_fetcher.fetch_clinical_data_async(onemg_url=candidate_1mg_url)
        candidate_salt = (candidate_clinical or {}).get('composition', '') or ''
        return "ok", candidate_salt, candidate_1mg_url

    async def _validate_matches(self, query: str, best_matches: list, ground_truth_salt: str, is_new: bool) -> list:
        """Filter matches by checking brand name similarity OR salt composition match."""
        valid_matches = []
        normalized_ground_truth = self._normalize_salt(ground_truth_salt)
        query_words = self._brand_bypass_tokens(query)
        query_identity = parse_identity(query)

        dead_fn = getattr(getattr(self, "engine", None), "dead_platforms", None)
        onemg_unavailable = "1mg" in dead_fn() if callable(dead_fn) else False

        for match in best_matches:
            platform = match['platform']
            price_name = match['name'].lower()

            candidate_identity = parse_identity(price_name)
            if query_identity.strength and candidate_identity.strength and (
                query_identity.strength_nums != candidate_identity.strength_nums
            ):
                # Preserve explicitly evidenced combination totals, e.g. 625 = 500+125.
                # A single-dose 1mg vs 0.5mg mismatch is never a combination.
                truth = parse_identity(ground_truth_salt)
                combo = (len(query_identity.strength_nums) == 1 and len(candidate_identity.strength_nums) > 1
                         and candidate_identity.strength_nums == truth.strength_nums
                         and all(dose.endswith(":mg") for dose in candidate_identity.strength)
                         and sum(map(Decimal, candidate_identity.strength_nums)) == Decimal(query_identity.strength_nums[0]))
                if not combo:
                    continue
            if query_identity.strength_nums == candidate_identity.strength_nums and not _units_compatible(query_identity, candidate_identity):
                continue
            if query_identity.form and candidate_identity.form and query_identity.form != candidate_identity.form:
                continue

            # Fast-path: If the candidate's name heavily overlaps with our original query,
            # we assume it's a direct brand match and bypass the expensive 1mg salt lookup.
            cand_words = self._brand_bypass_tokens(price_name)
            if query_words and cand_words:
                overlap = len(query_words.intersection(cand_words)) / len(query_words)
                if overlap >= 0.75:
                    logger.info(f"[{platform}] Brand match bypass: '{price_name}' closely matches query '{query}'.")
                    valid_matches.append(match)
                    continue

            # If the candidate IS the 1mg result we just used for ground truth (only applies to new medicines)
            if is_new and platform == '1mg':
                valid_matches.append(match)
                continue

            if not ground_truth_salt:
                logger.warning(f"[{platform}] No ground truth salt available. Accepting '{price_name}' blindly.")
                valid_matches.append(match)
                continue

            # Inline composition check (e.g. Truemeds / PlatinumRx include composition on search results)
            inline_comp = (match.get('composition') or '').strip()
            if inline_comp:
                normalized_inline = self._normalize_salt(inline_comp)
                if normalized_inline and _salt_is_molecular(normalized_inline):
                    if self._is_salt_match(normalized_inline, normalized_ground_truth):
                        logger.info(f"[{platform}] Inline composition match for '{price_name}'.")
                        valid_matches.append(match)
                    else:
                        logger.warning(
                            f"  -> INVALID: Inline salt mismatch for [{platform}] '{price_name}' "
                            f"(Truth: {normalized_ground_truth} | Got: {normalized_inline})"
                        )
                    continue

            if onemg_unavailable:
                logger.warning(
                    f"[{platform}] 1mg unavailable for salt verification — accepting '{price_name}' on relevance."
                )
                valid_matches.append(match)
                continue

            logger.info(f"[{platform}] Validating generic substitution: '{price_name}'...")

            status, candidate_salt, _ = await self._lookup_1mg_salt(price_name)
            if status == "error":
                onemg_unavailable = True
                logger.warning(f"[{platform}] 1mg lookup failed for '{price_name}' — falling back to relevance.")
                valid_matches.append(match)
                continue
            if status == "empty":
                # Empty 1mg search results can mean 1mg is blocked/down or lacks this
                # brand. Since the candidate already cleared pick_best_per_platform,
                # accept on relevance rather than wiping valid matches from healthy
                # platforms (PharmEasy, Truemeds, Apollo, Netmeds, MedPlus, etc.).
                logger.warning(
                    f"[{platform}] 1mg returned no results for '{price_name}' — accepting on relevance (no salt mismatch evidence)."
                )
                valid_matches.append(match)
                continue

            normalized_candidate = self._normalize_salt(candidate_salt)

            if not normalized_candidate:
                logger.warning(f"[{platform}] Salt lookup returned empty for '{price_name}' - accepting on relevance (lookup gap, not a mismatch).")
                valid_matches.append(match)
            elif self._is_salt_match(normalized_candidate, normalized_ground_truth):
                valid_matches.append(match)
            else:
                logger.warning(f"  -> INVALID: Salt mismatch (Truth: {normalized_ground_truth} | Got: {normalized_candidate})")

        return valid_matches

    def reset_state(self):
        for path in (STATE_FILE, CURSOR_FILE):
            if os.path.exists(path):
                try:
                    os.remove(path)
                except Exception as e:
                    logger.error(f"Error removing state file {path}: {e}")

    # Platform inferred from URL host, so a seeded URL cannot be filed under the
    # wrong platform by a typo. Keys match each scraper's platform_name.
    _HOST_PLATFORM = {
        "1mg.com": "1mg", "tata1mg.com": "1mg",
        "pharmeasy.in": "pharmeasy",
        "netmeds.com": "netmeds",
        "truemeds.in": "truemeds",
        "apollopharmacy.in": "apollo",
        "medplusmart.com": "medplus",
        "platinumrx.in": "platinumrx",
        "amazon.in": "amazon_pharmacy",
    }

    def _platform_from_url(self, url: str) -> str:
        try:
            parsed = urlsplit(url)
            if (parsed.scheme not in ("http", "https") or parsed.username or parsed.password
                    or parsed.port not in (None, 80, 443)):
                return ""
            host = parsed.hostname or ""
        except (TypeError, ValueError):
            return ""
        for domain, platform in self._HOST_PLATFORM.items():
            if host == domain or host.endswith("." + domain):
                return platform
        return ""

    def seed_urls(self, pairs: list, dry_run: bool = False):
        """Register known product URLs for medicines whose platform search fails.

        Each URL is FETCHED and relevance-checked against the medicine name before
        anything is stored, so a wrong or stale URL is rejected here rather than
        writing another product's price into this medicine's grid. Once stored,
        every later sync re-fetches that PDP automatically via _pdp_backfill.
        """
        from search_engine import compute_relevance_score

        for raw in pairs:
            if "=" not in raw:
                logger.error(f"Bad --seed-url (expected 'MEDICINE=URL'): {raw}")
                continue
            name, url = raw.split("=", 1)
            name, url = name.strip(), url.strip()
            platform = self._platform_from_url(url)
            if not platform:
                logger.error(f"Unrecognized pharmacy host, skipping: {url}")
                continue

            med = self.medicines_col.find_one(
                {"name": {"$regex": f"^{re.escape(name)}$", "$options": "i"}},
                {"_id": 1, "name": 1})
            if not med:
                logger.error(
                    f"'{name}' is not in the medicines collection. --seed-url "
                    f"adds a URL to a medicine that already exists; to add the "
                    f"medicine AND its URL in one step, use: "
                    f"--scrape \"{name}\" --url \"{url}\"")
                continue

            row = self.pdp_fetcher.fetch(platform, url)
            if not row:
                logger.error(f"[{platform}] Could not parse a product from {url}")
                continue
            score = compute_relevance_score(name, row["name"])
            if score < 0.2:
                logger.error(
                    f"[{platform}] REJECTED: page is '{row['name']}' which does "
                    f"not match '{name}' (score {score:.2f}). Wrong URL?")
                continue

            logger.info(
                f"[{platform}] '{row['name']}' sale={row['sale_price']} "
                f"stock={row['in_stock']} score={score:.2f}")
            if dry_run:
                logger.info(f"  (dry-run) would store URL for {med['name']}")
                continue

            self.prices_col.update_one(
                {"medicine_id": med["_id"], "platform": platform},
                {"$set": {
                    "medicine_id": med["_id"],
                    "medicine_name": med["name"],
                    "platform": platform,
                    "name": row["name"],
                    "url": url,
                    "mrp": row["mrp"],
                    "sale_price": row["sale_price"],
                    "price": row["sale_price"],
                    "pack_size": row.get("pack_size", ""),
                    "manufacturer": row.get("manufacturer", ""),
                    "in_stock": row["in_stock"],
                    "discount_percent": row.get("discount_percent", 0.0),
                    "source": "pdp_seed",
                    "last_updated": datetime.utcnow(),
                }},
                upsert=True,
            )
            logger.info(f"  Seeded {platform} URL for '{med['name']}'.")

    def _known_platform_urls(self, med_id) -> dict:
        """platform -> product URL already stored for this medicine.

        These are last sync's rows, so every URL was a real, reachable PDP for
        THIS medicine. That makes them a safe seed for a direct re-fetch on a
        platform whose search has since stopped surfacing the brand.
        """
        if not med_id:
            return {}
        try:
            rows = self.prices_col.find(
                {"medicine_id": med_id}, {"platform": 1, "url": 1})
            return {
                (r.get("platform") or "").lower(): r["url"]
                for r in rows
                if r.get("url", "").startswith("http")
            }
        except Exception as e:
            logger.warning(f"Could not read stored URLs for backfill: {e}")
            return {}

    def _urls_by_platform(self, urls) -> dict:
        """['https://www.netmeds.com/...', ...] -> {'netmeds': url, ...}

        Platform is inferred from the host, never from a caller-supplied label, so
        a URL cannot be filed under the wrong pharmacy. An unrecognized host is
        reported and dropped rather than guessed at.
        """
        out = {}
        for url in urls or []:
            url = (url or "").strip()
            if not url.startswith("http"):
                logger.error(f"[pdp] Not a URL, skipping: {url!r}")
                continue
            platform = self._platform_from_url(url)
            if not platform:
                logger.error(f"[pdp] Unrecognized pharmacy host, skipping: {url}")
                continue
            out[platform] = url
        return out

    async def _refresh_known_prices(self, query, med_id):
        """Try fresh, previously matched product URLs before platform search."""
        now = datetime.now(timezone.utc)
        try:
            rows = list(self.prices_col.find({"medicine_id": med_id}, {
                "platform": 1, "name": 1, "url": 1, "pack_size": 1,
                "manufacturer": 1, "image_url": 1, "mrp": 1, "sale_price": 1,
                "scraped_at": 1, "last_search_at": 1,
            }))
        except Exception:
            logger.warning("Could not load stored products; using normal search.")
            return [], set()

        enabled = {s.platform_name for s in self.engine.scrapers}
        targets = {}
        for row in rows:
            platform = row.get("platform")
            url = row.get("url") or ""
            last_search = row.get("last_search_at") or row.get("scraped_at")
            if not isinstance(last_search, datetime):
                continue
            if last_search.tzinfo is None:
                last_search = last_search.replace(tzinfo=timezone.utc)
            if not timedelta(0) <= now - last_search < timedelta(days=7):
                continue
            name = row.get("name")
            if (platform not in enabled or not isinstance(url, str) or not url.startswith("https://")
                    or self._platform_from_url(url) != platform
                    or not isinstance(name, str)
                    or not is_same_medicine(parse_identity(query), parse_identity(name))):
                continue
            targets[platform] = (row, last_search)

        results = await asyncio.gather(*[
            asyncio.to_thread(self.pdp_fetcher.fetch_for_refresh, platform, row["url"], row)
            for platform, (row, _) in targets.items()
        ], return_exceptions=True)
        verified = []
        for platform, result in zip(targets, results):
            if not isinstance(result, dict):
                continue
            row, last_search = targets[platform]
            identity = parse_identity(result["name"])
            if not (is_same_medicine(parse_identity(row["name"]), identity)
                    and is_same_medicine(parse_identity(query), identity)):
                continue
            old_pack_text = row.get("pack_size")
            old_pack = _extract_pack_spec(old_pack_text if isinstance(old_pack_text, str) else "") or _extract_pack_spec(row["name"])
            new_pack = _extract_pack_spec(result.get("pack_size") or "") or _extract_pack_spec(result["name"])
            if not old_pack or old_pack != new_pack:
                continue
            result["pack_size"] = result.get("pack_size") or row.get("pack_size", "")
            result["last_search_at"] = last_search
            if pick_best_per_platform(query, [result]):
                verified.append(result)
                self.engine.record_direct_refresh(platform)
        return verified, set(targets)

    async def _pdp_backfill(self, query: str, best_matches: list,
                            existing_med_id=None, extra_urls=None, skip_platforms=()) -> list:
        """Fill platforms search missed by re-fetching their known product page.

        Returns the merged, re-scored match list. Every PDP row passes through the
        SAME brand+dose relevance filter as search rows, so a stale URL that now
        points at a different product is rejected rather than written as this
        medicine's price.

        `extra_urls` is a platform -> URL map supplied for THIS run (the --url
        flag). It exists because the stored-URL path cannot help a medicine that
        is not in the DB yet: a brand no platform's search will surface never gets
        a first record, so it never gets a stored URL, so the backfill it needs can
        never trigger. A hand-collected URL breaks that deadlock.

        Two deliberate differences from stored URLs:
          * they are fetched even for a platform search already covered, because a
            human-verified URL is better evidence than a search hit that merely
            cleared the 0.2 floor. Both go into pick_best_per_platform and the
            higher-scoring row wins, so this can only improve the pick.
          * they take precedence over a stored URL for the same platform.
        """
        covered = {m['platform'].lower() for m in best_matches}
        all_platforms = {s.platform_name.lower() for s in self.engine.scrapers}
        gaps = all_platforms - covered

        seeded = self._urls_by_platform(extra_urls)
        # Stored URLs only fill a gap; seeded URLs always compete.
        known = self._known_platform_urls(existing_med_id)
        targets = {p: known[p] for p in gaps if p in known and p not in skip_platforms}
        targets.update(seeded)

        if not targets:
            if not gaps:
                return best_matches
            logger.info(
                f"[pdp] {len(gaps)} platform(s) missing for '{query}' and no "
                f"stored URL to re-fetch: {sorted(gaps)}. Pass "
                f"--url '<product page URL>' to supply one.")
            return best_matches

        logger.info(f"[pdp] Direct re-fetch for {sorted(targets)} on '{query}'")
        rows = await asyncio.gather(*[
            asyncio.to_thread(self.pdp_fetcher.fetch, platform, url)
            for platform, url in targets.items()
        ], return_exceptions=True)

        fetched = []
        for row in rows:
            if isinstance(row, dict):
                fetched.append(row)
            elif isinstance(row, Exception):
                logger.warning(f"[pdp] fetch failed: {row}")
        if not fetched:
            return best_matches

        merged = pick_best_per_platform(query, best_matches + fetched)
        gained = {m['platform'].lower() for m in merged} - covered
        if gained:
            logger.info(f"[pdp] Recovered platform(s) via direct PDP: {sorted(gained)}")
        return merged

    @staticmethod
    def _clean_candidate_query(raw_name: str) -> str:
        """Strip trailing pack-count phrases (e.g. \"10's\", \"- Strip of 10 Tablets\") into a clean medicine query."""
        text = " ".join(str(raw_name or "").split()).strip()
        if not text:
            return ""
        text = re.sub(
            r"\s*[-–—]?\s*\b(?:strip|pack|box|bottle|jar|tube|vial)\s+of\s+\d+\s*(?:tablets?|tabs?|capsules?|caps?|units?)?\b.*$",
            "",
            text,
            flags=re.IGNORECASE,
        )
        text = re.sub(r"\s+\b\d+\s*'?s\b\s*$", "", text, flags=re.IGNORECASE)
        return " ".join(text.split()).strip(" -–—")

    async def _discover_same_salt_candidates(
        self,
        query: str,
        med_id,
        all_results: list,
        best_matches: list,
        clinical_info: dict,
        existing_med_doc: Optional[dict],
        ground_truth_salt: str,
        verify_unlabelled: bool = False,
        max_verify: int = 4,
    ) -> list:
        """Identify & queue genuine same-salt alternative brands not yet in db.medicines."""
        db = getattr(self, "db", None)
        if db is None:
            return []
        norm_truth = self._normalize_salt(ground_truth_salt)
        if not norm_truth or not _salt_is_molecular(norm_truth):
            return []

        from db_queue import enqueue_discovery_candidates, is_valid_discovery_query, medicine_exists_by_identity

        query_ident = parse_identity(query, ground_truth_salt)
        matched_names = {self._clean_candidate_query(m.get("name", "")).lower() for m in (best_matches or [])}
        confirmed = []
        seen_clean = set()

        def _consider_confirmed(raw_cand: str):
            clean = self._clean_candidate_query(raw_cand)
            key = clean.lower()
            if not clean or key in seen_clean or key in matched_names:
                return
            if not is_valid_discovery_query(clean):
                return
            cand_ident = parse_identity(clean, ground_truth_salt)
            if not cand_ident.brand or cand_ident.brand == query_ident.brand:
                return
            if is_same_medicine(query_ident, cand_ident):
                return
            seen_clean.add(key)
            confirmed.append(clean)

        # 1. Verified substitutes from 1mg clinical page / existing medicine doc (0 extra HTTP calls)
        raw_subs = (clinical_info or {}).get("substitutes") or (existing_med_doc or {}).get("substitutes") or []
        for sub in raw_subs:
            sub_name = sub.get("name", "") if isinstance(sub, dict) else str(sub or "")
            _consider_confirmed(sub_name)

        # 2. Candidates returned during multi-platform search (inline composition first; optional 1mg verify)
        dead_fn = getattr(getattr(self, "engine", None), "dead_platforms", None)
        onemg_unavailable = "1mg" in dead_fn() if callable(dead_fn) else False
        unlabelled = []
        for res in (all_results or []):
            clean = self._clean_candidate_query(res.get("name", ""))
            key = clean.lower()
            if not clean or key in seen_clean or key in matched_names:
                continue
            if not is_valid_discovery_query(clean):
                continue
            cand_ident = parse_identity(clean, ground_truth_salt)
            if not cand_ident.brand or cand_ident.brand == query_ident.brand:
                continue
            if is_same_medicine(query_ident, cand_ident):
                continue
            # Require strength & form parity before considering a substitute for query's exact salt/form
            if query_ident.strength_nums and cand_ident.strength_nums != query_ident.strength_nums:
                continue
            if query_ident.form and cand_ident.form and cand_ident.form != query_ident.form:
                continue

            inline_comp = (res.get("composition") or "").strip()
            if inline_comp:
                norm_inline = self._normalize_salt(inline_comp)
                if norm_inline and _salt_is_molecular(norm_inline):
                    if self._is_salt_match(norm_inline, norm_truth):
                        seen_clean.add(key)
                        confirmed.append(clean)
                    continue

            if verify_unlabelled and not onemg_unavailable and clean not in unlabelled:
                unlabelled.append(clean)

        checked = 0
        for cand_name in unlabelled:
            if checked >= max_verify or onemg_unavailable:
                break
            if cand_name.lower() in seen_clean:
                continue
            if medicine_exists_by_identity(db, cand_name, expected_salt=ground_truth_salt):
                seen_clean.add(cand_name.lower())
                continue
            checked += 1
            status, cand_salt, _ = await self._lookup_1mg_salt(cand_name)
            if status == "error":
                onemg_unavailable = True
                break
            if status != "ok" or not cand_salt:
                continue
            norm_cand = self._normalize_salt(cand_salt)
            if norm_cand and _salt_is_molecular(norm_cand) and self._is_salt_match(norm_cand, norm_truth):
                seen_clean.add(cand_name.lower())
                confirmed.append(cand_name)

        if not confirmed:
            return []

        queued = enqueue_discovery_candidates(
            db,
            confirmed,
            source="substitute_discovery",
            parent_med_id=med_id,
            expected_salt=ground_truth_salt,
            max_enqueue=10,
        )
        if queued:
            logger.info(
                f"Queued {len(queued)} verified same-salt alternative(s) for '{query}' "
                f"({ground_truth_salt}): {queued}"
            )
        return queued

    async def _process_medicine(self, query: str, existing_med_id=None,
                                force_clinical=False, seed_urls=None, run_id: str = None,
                                allow_substitute_discovery: bool = True,
                                verify_dropped_substitutes: bool = False,
                                expand_substitutes: bool = False,
                                require_vendor_consensus: bool = False,
                                allow_pack_only: bool = False,
                                vendor_invoice_name: str = "",
                                vendor_invoice_pack: str = "",
                                vendor_reference_url: str = ""):
        """Searches all platforms and updates MongoDB."""
        t0 = time.time()
        requested_pack = None
        pack_unit = ""
        if require_vendor_consensus:
            self._last_vendor_error = None
            self._last_vendor_resolved_query = None
            self._last_vendor_pack_only = None
            normalized_query, requested_pack, pack_unit = _vendor_invoice_query(
                query, vendor_invoice_name, vendor_invoice_pack,
            )
            if normalized_query != query:
                query = normalized_query
                self._last_vendor_resolved_query = query
        logger.info(f"--- Processing: '{query}' (run_id: {run_id or 'none'}) ---")
        
        # Existing price-only refreshes may skip search where the stored SKU
        # supplies verified price/stock evidence. Clinical and vendor enrichment
        # always retain the original discovery and consensus path.
        direct_results, attempted_direct = [], set()
        refresh = (
            existing_med_id and isinstance(self.engine, UnifiedSearchEngine)
            and not (force_clinical or seed_urls or require_vendor_consensus or allow_pack_only
                     or expand_substitutes or verify_dropped_substitutes)
            and os.getenv("MEDLENS_HTTP_FIRST", "1") != "0"
        )
        if refresh:
            direct_results, attempted_direct = await self._refresh_known_prices(query, existing_med_id)
            covered = {row["platform"] for row in direct_results}
            remaining = [s for s in self.engine.scrapers if s.platform_name not in covered]
            logger.info("[refresh] %s: %d verified direct products; %d platform searches",
                        query, len(covered), len(remaining))
            all_results = direct_results + await self.engine.search_selected_async(
                query, remaining, http_first=bool(attempted_direct))
        else:
            all_results = await self.engine.search_all_async(query)
        if require_vendor_consensus:
            bare_brand = brand_prefix(query)
            # Try the shorter brand query before concluding that a noisy
            # invoice title or a missing strength cannot be matched.
            wanted = _vendor_identity(query)
            exact_rows = [row for row in all_results if is_same_medicine(
                wanted, _vendor_identity(row.get("name") or ""),
            ) and (not requested_pack or _vendor_pack(row) == requested_pack)]
            if not exact_rows and bare_brand and bare_brand != query.casefold():
                all_results += await self.engine.search_all_async(bare_brand)

        if not all_results:
            if require_vendor_consensus:
                self._last_vendor_error = "VENDOR_NO_PRODUCT_MATCH"
            logger.warning(f"No results found for '{query}' on any platform.")
            return False

        if require_vendor_consensus and requested_pack:
            matching_pack = [row for row in all_results if _vendor_pack(row) == requested_pack]
            if not matching_pack:
                self._last_vendor_error = "VENDOR_PACK_UNVERIFIED"
                return False
            all_results = matching_pack

        topical_pack = bool(requested_pack and requested_pack[1] == "weight"
                            and re.search(rf"\b{_TOPICAL_FORM}\b", query, re.I))
        if require_vendor_consensus and not _vendor_identity(query).strength and not topical_pack:
            strength = _vendor_strength(query, all_results)
            if strength:
                query = f"{query} {strength}"
                self._last_vendor_resolved_query = query
            elif not allow_pack_only:
                wanted = _vendor_identity(query)
                brand_matches = [
                    _vendor_identity(row.get("name") or "") for row in all_results
                    if _vendor_identity(row.get("name") or "").brand_tokens == wanted.brand_tokens
                ]
                if not brand_matches or any(match.strength for match in brand_matches):
                    self._last_vendor_error = "VENDOR_STRENGTH_UNVERIFIED" if brand_matches else "VENDOR_NO_PRODUCT_MATCH"
                    return False

        # 2. Filter best matches
        best_matches = pick_best_per_platform(query, all_results)

        # 2b. Exact-brand second pass. A platform's own search often ranks a
        # low-visibility brand below same-salt substitutes for a multiword query
        # (e.g. "Pactol 650" returns Crocin/Calpol/Pacimol, never Pactol), so
        # that platform contributes zero relevant rows. Retry ONLY the platforms
        # that came back with nothing, using the bare brand ("Pactol"), which
        # ranks the exact product higher. The merged set is re-filtered by the
        # same brand+dose scorer, so no substitute can leak into the price grid.
        brand = brand_prefix(query)
        if brand and brand.lower() != query.lower().strip():
            covered = {m['platform'] for m in best_matches}
            missing = [s for s in self.engine.scrapers
                       if s.platform_name not in covered]
            if missing:
                retry_raw = await self.engine.search_selected_async(brand, missing)
                if retry_raw:
                    all_results = all_results + retry_raw
                    if require_vendor_consensus and requested_pack:
                        all_results = [row for row in all_results if _vendor_pack(row) == requested_pack]
                    best_matches = pick_best_per_platform(query, all_results)

        # 2c. Direct-PDP third pass. Some platforms' search NEVER ranks a
        # low-visibility brand above its same-salt substitutes, even for the bare
        # brand — the product is listed and purchasable, but unreachable through
        # search (confirmed live for 6 of 8 platforms on "Pactol 650"). For those,
        # fetch the product page directly IF we already know its URL from a
        # previous sync. Product URLs carry unguessable ids, so this only ever
        # re-fetches a URL already stored — it never guesses one.
        if attempted_direct:
            # Do not retry failed strict evidence through the loose PDP parser.
            best_matches = await self._pdp_backfill(
                query, best_matches, existing_med_id, seed_urls,
                skip_platforms=attempted_direct)
        else:
            best_matches = await self._pdp_backfill(
                query, best_matches, existing_med_id, seed_urls)

        if require_vendor_consensus and requested_pack:
            best_matches = [row for row in best_matches if _vendor_pack(row) == requested_pack]

        if not best_matches:
            if require_vendor_consensus:
                self._last_vendor_error = "VENDOR_NO_PRODUCT_MATCH"
            logger.warning(f"No relevant results matched '{query}'.")
            return False

        # Sort by price
        best_matches.sort(key=lambda x: x['sale_price'] if x['sale_price'] > 0 else 99999)
        
        # 3. Fetch clinical data (if new medicine or forced)
        clinical_info = {}
        clinical_platform = None
        if not existing_med_id or force_clinical:
            onemg_url = next((m['url'] for m in best_matches if m['platform'] == '1mg'), None)
            netmeds_url = next((m['url'] for m in best_matches if m['platform'] == 'netmeds'), None)
            
            logger.info("Fetching clinical data...")
            clinical_info = await self.clinical_fetcher.fetch_clinical_data_async(onemg_url=onemg_url, netmeds_url=netmeds_url)
            # The vendor HTTP worker uses 1mg details; if both URLs exist, provenance is ambiguous.
            clinical_platform = "1mg" if onemg_url and not netmeds_url else "netmeds" if netmeds_url and not onemg_url else None

            if not require_vendor_consensus and not clinical_info.get('composition'):
                api_composition = self._pick_valid_inline_composition(best_matches)
                if api_composition:
                    clinical_info['composition'] = api_composition

        evidence_sources = []
        self._last_vendor_pack_only = None
        if require_vendor_consensus:
            best_matches = [match for match in best_matches if is_same_medicine(
                _vendor_identity(query), _vendor_identity(match.get("name") or ""))]
            evidence_rows = best_matches
            if vendor_reference_url and best_matches:
                from scrapers.vendor_reference import fetch_vendor_reference
                reference = await asyncio.to_thread(fetch_vendor_reference, vendor_reference_url)
                if reference:
                    # Corroborate composition only. Retailer manufacturer
                    # labels can differ, and the reviewed page cannot set pack,
                    # manufacturer or price data on the catalogue record.
                    evidence_rows = [*best_matches, reference]
            proven_salt, evidence_sources = self._vendor_salt_consensus(
                query, evidence_rows, clinical_info, clinical_platform, require_percentages=topical_pack,
            )
            if not proven_salt:
                if allow_pack_only:
                    pack_only = self._resolve_pack_size(clinical_info, best_matches)
                    if pack_only:
                        # Pack-only fallback: never write unverified salt or touch prices.
                        new_ident = parse_identity(query)
                        prefix = brand_prefix(query)
                        if prefix and hasattr(self, "medicines_col") and self.medicines_col is not None:
                            for cand in self.medicines_col.find(
                                {"normalized_name": {"$regex": f"^{re.escape(prefix)}", "$options": "i"}}
                            ):
                                cand_ident = parse_identity(
                                    cand.get("normalized_name") or cand.get("name") or "",
                                    cand.get("salt", ""),
                                )
                                if is_same_medicine(new_ident, cand_ident) and not cand.get("pack_size"):
                                    self.medicines_col.update_one(
                                        {"_id": cand["_id"]},
                                        {"$set": {"pack_size": pack_only, "updated_at": datetime.utcnow()}},
                                    )
                                    break
                        self._last_vendor_pack_only = {
                            "pack_size": pack_only,
                            "dosage_form": (clinical_info.get("dosage_form") or "").strip(),
                        }
                        logger.info("Pack-only evidence captured for %r (salt/prices untouched)", query)
                        return True
                self._last_vendor_error = "VENDOR_SALT_UNVERIFIED"
                logger.warning("Vendor salt lookup lacks consistent independent composition evidence for %r", query)
                return False
            clinical_info["composition"] = proven_salt
            if requested_pack and pack_unit:
                clinical_info["pack_size"] = f"{requested_pack[0]:g} {pack_unit}"

        # 3.5 Validate matches using salt comparison
        existing_med_doc = None
        if existing_med_id:
            existing_med_doc = self.medicines_col.find_one({"_id": ObjectId(existing_med_id)})
            
        ground_truth_salt = clinical_info.get('composition', '') if not existing_med_id else (existing_med_doc.get('salt', '') if existing_med_doc else '')

        # Garbage-truth guard: an existing record's stored `salt` (or a freshly
        # scraped composition) is sometimes webpage PROSE, e.g. "a combination of"
        # or "...composition consists of...". Trusting that as ground truth rejects
        # every genuinely-correct match (the reported budetrol bug: truth
        # 'a combination of' vs got 'budesonide formoterol'). Only trust a salt that
        # looks molecular; otherwise drop to empty and let _validate_matches accept
        # on relevance (these matches already cleared per-platform scoring).
        if ground_truth_salt and not _salt_is_molecular(self._normalize_salt(ground_truth_salt)):
            logger.warning(
                f"Stored/scraped ground-truth salt looks like prose, not a "
                f"molecule — ignoring for validation: {ground_truth_salt[:60]!r}")
            ground_truth_salt = ""

        logger.info(f"Ground truth salt for validation: '{ground_truth_salt}'")
        best_matches = await self._validate_matches(query, best_matches, ground_truth_salt, is_new=not existing_med_id)
        
        if not best_matches:
            logger.warning(f"No valid matches passed salt validation for '{query}'.")
            return False

        # 4. Save to database
        med_id = existing_med_id
        resolved_pack_size = self._resolve_pack_size(clinical_info, best_matches)
        
        # Insert/Update Medicine record
        if not existing_med_id:
            logger.info("Inserting new medicine record...")
            normalized_name = query.lower().strip()
            salt_raw = clinical_info.get('composition', '')
            # normalized_salt is the dosage-stripped salt the live search groups
            # on (search_service groups by normalized_salt). Use the SAME helper
            # that produces the rest of the collection's values (e.g. Ibuprofen
            # (600mg) -> "ibuprofen") so new records group with existing ones.
            normalized_salt = self._normalize_salt(salt_raw)
            # Garbage-salt guard: scraped `composition` is sometimes webpage PROSE
            # ("...composition consists of paracetamol...manufactured by...") rather
            # than a molecular salt. Writing that as normalized_salt/primary_salt_key
            # creates a bogus one-off group that corrupts search grouping. Trust it
            # only when it looks molecular (1-5 tokens, no prose markers); otherwise
            # store empty salt keys and let identity/dedup resolve later.
            salt_is_clean = bool(normalized_salt) and _salt_is_molecular(normalized_salt)
            if salt_raw and not salt_is_clean:
                logger.warning(
                    f"Non-composition salt ignored for '{normalized_name}' "
                    f"(looks like prose, not a molecule): {salt_raw[:60]!r}")
                salt_raw = ""
                normalized_salt = ""
            primary_salt_key = (
                salt_raw.lower().replace(' ', '_') if salt_is_clean else normalized_name)
            # Ensure safe structure for DB
            med_doc = {
                # Store the lowercased form for consistency with the existing
                # collection (every other record's `name` is lowercased).
                "name": normalized_name,
                "normalized_name": normalized_name,
                "normalized_salt": normalized_salt,
                "primary_salt_key": primary_salt_key,
                "salt": salt_raw,
                "manufacturer": clinical_info.get('manufacturer', ''),
                "description": clinical_info.get('description', ''),
                "uses": clinical_info.get('uses', []),
                "side_effects": clinical_info.get('side_effects', []),
                "how_it_works": clinical_info.get('how_it_works', ''),
                "how_to_use": clinical_info.get('how_to_use', ''),
                "missed_dose": clinical_info.get('missed_dose', ''),
                "quick_tips": clinical_info.get('quick_tips', []),
                "safety_advice": clinical_info.get('safety_advice', {}),
                "fact_box": clinical_info.get('fact_box', {}),
                "prescription_status": clinical_info.get('prescription_status', ''),
                "administration_route": clinical_info.get('administration_route', ''),
                "dosage_form": clinical_info.get('dosage_form', ''),
                "pack_size": resolved_pack_size,
                "faq": clinical_info.get('faqs', []),
                # Entity-graph edges + storage: detail_scraper already extracts
                # these (substitutes/drug_interactions top-10, storage) — persist
                # them so alternatives/interaction content and future graph links
                # aren't discarded. Additive fields; existing readers ignore them.
                "substitutes": clinical_info.get('substitutes', []),
                "drug_interactions": clinical_info.get('drug_interactions', []),
                "storage": clinical_info.get('storage', ''),
                "created_at": datetime.utcnow(),
                "updated_at": datetime.utcnow()
            }
            
            # Check if it already exists. Exact normalized_name first; then an
            # IDENTITY-BASED match so the same product written with trivial
            # surface differences ("brucare 600mg" vs "brucare 600mg tablets"
            # vs "Brucare-600 Tab") updates the existing record instead of
            # inserting a duplicate. We fetch candidates cheaply by brand prefix
            # (indexed-friendly anchored regex on normalized_name) and then
            # confirm each with the structured resolver, which matches on
            # (brand, dose, form) and uses salt as a guard so unrelated drugs
            # (Mucare vs Brucare, 400 vs 600, wrong salt) can never collide.
            if requested_pack:
                existing = _existing_vendor_pack_medicine(
                    self.medicines_col, query, vendor_invoice_name or query, requested_pack,
                )
                if not existing and self.medicines_col.find_one({"normalized_name": normalized_name}):
                    self._last_vendor_error = "VENDOR_EXISTING_PACK_CONFLICT"
                    return False
            else:
                existing = self.medicines_col.find_one({"normalized_name": normalized_name})
            if not existing and not requested_pack:
                new_ident = parse_identity(normalized_name, salt_raw)
                prefix = brand_prefix(normalized_name)
                if prefix:
                    anchored = f"^{re.escape(prefix)}"
                    for cand in self.medicines_col.find(
                            {"normalized_name": {"$regex": anchored, "$options": "i"}}):
                        cand_ident = parse_identity(
                            cand.get("normalized_name") or cand.get("name") or "",
                            cand.get("salt", ""))
                        if is_same_medicine(new_ident, cand_ident):
                            existing = cand
                            logger.info(
                                f"Matched existing record "
                                f"'{cand.get('normalized_name')}' for "
                                f"'{normalized_name}' (identity: {new_ident.key}) "
                                f"— updating, not inserting.")
                            break
            if require_vendor_consensus:
                med_doc.update(salt_evidence_sources=evidence_sources, salt_evidence_salt=salt_raw, salt_evidence_checked_at=datetime.utcnow(), salt_verified=True)
            if existing:
                med_id = existing['_id']
                if requested_pack:
                    self._last_vendor_resolved_query = existing.get("normalized_name") or query
                # Update clinical fields if empty
                update_fields = {}
                for k, v in med_doc.items():
                    if k not in ['created_at', 'name', 'normalized_name'] and v and not existing.get(k):
                        update_fields[k] = v
                if require_vendor_consensus:
                    update_fields.update({
                        "salt": salt_raw, "normalized_salt": normalized_salt, "primary_salt_key": primary_salt_key,
                        "salt_evidence_sources": evidence_sources, "salt_evidence_salt": salt_raw, "salt_evidence_checked_at": datetime.utcnow(),
                        "salt_verified": True,
                    })
                    if existing.get("salt") and existing["salt"] != salt_raw:
                        update_fields["salt_review_previous"] = existing["salt"]
                if update_fields:
                    update_fields['updated_at'] = datetime.utcnow()
                    self.medicines_col.update_one({"_id": med_id}, {"$set": update_fields})
            else:
                result = self.medicines_col.insert_one(med_doc)
                med_id = result.inserted_id
        else:
            # Updating existing medicine clinical data
            if force_clinical and clinical_info:
                logger.info("Updating existing clinical data...")
                update_fields = {
                    "updated_at": datetime.utcnow()
                }
                raw_salt = clinical_info.get('salt') or clinical_info.get('composition')
                if raw_salt:
                    norm_salt = self._normalize_salt(raw_salt)
                    existing_proven = existing_med_doc and existing_med_doc.get("salt_verified") is True and len(existing_med_doc.get("salt_evidence_sources") or []) >= 2
                    if existing_proven and raw_salt.strip().casefold() != str(existing_med_doc.get("salt") or "").strip().casefold():
                        logger.warning("Existing independently verified composition differs from single-source refresh; keeping existing salt.")
                    elif norm_salt and _salt_is_molecular(norm_salt):
                        update_fields['salt'] = raw_salt
                        update_fields['normalized_salt'] = norm_salt
                        update_fields['primary_salt_key'] = raw_salt.lower().replace(' ', '_')
                    else:
                        logger.warning(
                            f"Skipping prose salt on clinical update: "
                            f"{str(raw_salt)[:60]!r}")

                for key in ['manufacturer', 'description', 'uses', 'side_effects',
                            'how_it_works', 'how_to_use', 'missed_dose', 'quick_tips',
                            'safety_advice', 'fact_box', 'prescription_status',
                            'administration_route', 'dosage_form',
                            'substitutes', 'drug_interactions', 'storage']:
                    if not clinical_info.get(key):
                        continue
                    update_fields[key] = clinical_info[key]
                
                if resolved_pack_size:
                    update_fields['pack_size'] = resolved_pack_size

                if clinical_info.get('faqs'):
                    update_fields['faq'] = clinical_info['faqs']
                    
                self.medicines_col.update_one({"_id": med_id}, {"$set": update_fields})

        # 5. Update Prices collection
        priced = self._sanitize_prices(best_matches)
        if not priced:
            if require_vendor_consensus and med_id and clinical_info.get("composition"):
                # Corroborated salt/pack evidence was already saved on `medicines`.
                # Keep existing price rows untouched and still report success so
                # vendor_salt_worker does not retry an out-of-stock/zero-price SKU.
                logger.info(
                    f"No sane prices for '{query}' — keeping existing prices; "
                    f"corroborated vendor salt/pack evidence was saved."
                )
                return True
            # A scrape that yields NO sane prices must not wipe good prices that
            # are already stored — keep them and skip the rewrite. Otherwise one
            # bad scrape (all zero / all rejected) would blank a medicine's whole
            # price grid on the frontend.
            logger.warning(
                f"No sane prices for '{query}' — keeping existing prices, "
                f"skipping price rewrite.")
            return False

        logger.info(f"Saving {len(priced)} prices to database...")

        # Snapshot the CURRENT live rows before we overwrite them. These rows are
        # last sync's prices, so they are the correct baseline for "did the price
        # change?" — no separate history read needed.
        old_rows = {
            r.get("platform"): r
            for r in self.prices_col.find(
                {"medicine_id": med_id},
                {"platform": 1, "sale_price": 1, "mrp": 1},
            )
        }

        # Build the full replacement rows up front so the write is one bulk op,
        # not N round trips (removes the crash-mid-loop zero-price window).
        now = datetime.utcnow()
        import hashlib
        price_entries = []
        for med in priced:
            price_entries.append({
                "medicine_id": med_id,
                "medicine_name": query,
                "platform": med['platform'].lower(),
                "name": med['name'].replace('\u20b9', 'Rs.').replace('₹', 'Rs.'),
                "url": med['url'],
                "mrp": med['mrp'],
                "sale_price": med['sale_price'],
                "price": med['sale_price'],
                "pack_size": med.get('pack_size', ''),
                "manufacturer": med.get('manufacturer', ''),
                "in_stock": med.get('in_stock', True),
                "discount_percent": med.get('discount_percent', 0.0),
                "match_percentage": med.get('match_percentage', 0),
                "image_url": med.get('image_url', ''),
                "freshness_state": "Fresh",
                "scraped_at": now,
                "last_search_at": med.get("last_search_at", now),
                "sync_run_id": run_id or "legacy_sync",
                "raw_scraped_title": med['name'],
                "scraper_engine_version": "v2.5.0",
                "match_confidence": round(med.get('match_percentage', 100) / 100.0, 2),
                "payload_hash": hashlib.sha256(med['name'].encode('utf-8')).hexdigest()[:16],
                "updated_at": now
            })

        # Append-only history: one row per platform whose price actually moved
        # (or is newly listed) since last sync. Unchanged platforms add nothing,
        # so growth is bounded by real price movement, not run frequency.
        history_rows = self._history_rows_for(med_id, query, price_entries, old_rows, now)

        if run_id and med_id:
            from db_queue import finalize_sync_atomic
            duration_ms = int((time.time() - t0) * 1000)
            dead_fn = getattr(getattr(self, "engine", None), "dead_platforms", None)
            dead_platforms = dead_fn() if callable(dead_fn) else set()
            if attempted_direct:
                # Failure to confirm a known SKU is not proof it was delisted.
                dead_platforms = set(dead_platforms) | attempted_direct
            committed, reason = finalize_sync_atomic(
                self.client, self.db, med_id, run_id,
                price_entries, history_rows, duration_ms,
                dead_platforms=dead_platforms,
            )
            if not committed:
                logger.warning(f"Atomic finalize failed for '{query}': {reason}")
                return False
        else:
            checked_platforms = None
            if attempted_direct:
                checked_platforms = {
                    e["platform"] for e in price_entries
                } | (set(old_rows) - attempted_direct)
            if require_vendor_consensus:
                checked_platforms = {
                    s.platform_name.lower()
                    for s in getattr(getattr(self, "engine", None), "scrapers", [])
                    if getattr(s, "platform_name", None)
                } | {e["platform"].lower() for e in price_entries if e.get("platform")}
                checked_platforms = checked_platforms or None
            if checked_platforms is None:
                self._write_prices_atomic(med_id, price_entries, history_rows)
            else:
                self._write_prices_atomic(
                    med_id, price_entries, history_rows,
                    checked_platforms=checked_platforms,
                )

        if history_rows:
            logger.info(
                f"Recorded {len(history_rows)} price change(s) to history for '{query}'.")
        logger.info(f"Successfully scraped and synced '{query}'.\n")

        if allow_substitute_discovery and ground_truth_salt:
            try:
                queued_subs = await self._discover_same_salt_candidates(
                    query=query,
                    med_id=med_id,
                    all_results=all_results,
                    best_matches=best_matches,
                    clinical_info=clinical_info,
                    existing_med_doc=existing_med_doc,
                    ground_truth_salt=ground_truth_salt,
                    verify_unlabelled=verify_dropped_substitutes or expand_substitutes,
                )
                if expand_substitutes and queued_subs:
                    db = getattr(self, "db", None)
                    for sub_query in queued_subs[:5]:
                        logger.info(f"Expanding same-salt alternative '{sub_query}' across all platforms...")
                        sub_ok = await self._process_medicine(
                            sub_query,
                            existing_med_id=None,
                            force_clinical=True,
                            run_id=run_id,
                            allow_substitute_discovery=False,
                            verify_dropped_substitutes=False,
                            expand_substitutes=False,
                        )
                        if db is not None and getattr(db, "search_misses", None) is not None:
                            miss_filter = {"normalized_query": sub_query.lower(), "status": "PENDING_DISCOVERY"}
                            if sub_ok:
                                db.search_misses.update_one(
                                    miss_filter,
                                    {
                                        "$set": {"status": "SCRAPED", "last_discovery_attempt_at": datetime.utcnow()},
                                        "$unset": {"next_discovery_at": "", "last_discovery_error": ""},
                                        "$inc": {"discovery_attempts": 1},
                                    },
                                )
                            else:
                                from db_queue import mark_discovery_failure
                                miss = db.search_misses.find_one(miss_filter, {"_id": 1})
                                if miss:
                                    mark_discovery_failure(db, miss["_id"], "NO_VALIDATED_PRICES")
                        await asyncio.sleep(0.5)
            except Exception as e:
                logger.warning(f"Same-salt substitute discovery error for '{query}' (ignoring): {e}")

        return True

    @staticmethod
    def _history_rows_for(med_id, query, price_entries, old_rows, scraped_at):
        """Pure diff: return a price_history doc for each priced row whose platform
        is newly listed OR whose sale_price/mrp differs from the last stored value.

        Unchanged platforms yield nothing, so the history collection grows only
        with genuine price movement. Kept pure (no I/O) so it is unit-testable.
        """
        rows = []
        for entry in price_entries:
            platform = entry["platform"]
            prev = old_rows.get(platform)
            changed = (
                prev is None
                or prev.get("sale_price") != entry["sale_price"]
                or prev.get("mrp") != entry["mrp"]
            )
            if not changed:
                continue
            rows.append({
                "medicine_id": med_id,
                "medicine_name": query,
                "platform": platform,
                "sale_price": entry["sale_price"],
                "mrp": entry["mrp"],
                "in_stock": entry.get("in_stock", True),
                "scraped_at": scraped_at,
            })
        return rows

    def _write_prices_atomic(self, med_id, price_entries, history_rows, checked_platforms=None):
        """Replace the live price grid and append history as ONE atomic unit.

        delete(prices) + insert(prices) + insert(price_history) run inside a
        transaction so a crash can never leave a medicine with zero/partial
        prices (the old delete-then-N-inserts left exactly that window). When
        `checked_platforms` is provided, only rows for those platforms are
        deleted so prices from unchecked platforms are preserved. Falls
        back to a best-effort non-transactional path if the deployment can't do
        transactions (e.g. a standalone mongod in local dev)."""
        def _ops(session=None):
            delete_filter = {"medicine_id": med_id}
            if checked_platforms:
                delete_filter["platform"] = {
                    "$in": sorted({str(p).lower() for p in checked_platforms if p})
                }
            self.prices_col.delete_many(delete_filter, session=session)
            if price_entries:
                self.prices_col.insert_many(price_entries, session=session)
            if history_rows:
                self.history_col.insert_many(history_rows, session=session)

        try:
            with self.client.start_session() as session:
                session.with_transaction(lambda s: _ops(session=s))
        except Exception as e:
            # Standalone servers raise on start_session/with_transaction. Degrade
            # to build-list -> delete -> bulk insert: still one delete + one bulk
            # insert (not N), so the exposure window is a single round trip, not
            # a per-row loop.
            logger.warning(
                f"Transactional price write unavailable ({e}); "
                f"falling back to non-transactional bulk write.")
            _ops(session=None)

    async def scrape_new_async(self, query: str, seed_urls=None, expand_substitutes: bool = False) -> bool:
        """Async variant of scrape_new for callers that own the event loop / browser lifecycle."""
        return bool(await self._process_medicine(
            query, existing_med_id=None, force_clinical=True,
            seed_urls=seed_urls, verify_dropped_substitutes=True,
            expand_substitutes=expand_substitutes))

    async def scrape_new_batch_async(self, queries, seed_urls_map=None) -> dict:
        """
        Scrape a batch of new medicine queries in a single event loop & browser session,
        shutting down Playwright once at the end and recording source health telemetry.
        """
        seed_urls_map = seed_urls_map or {}
        results = {}
        try:
            for query in queries:
                try:
                    ok = await self.scrape_new_async(query, seed_urls=seed_urls_map.get(query))
                    results[query] = bool(ok)
                except Exception as e:
                    logger.exception(f"Discovery failed for '{query}': {e}")
                    results[query] = False
                await asyncio.sleep(0.5)
        finally:
            if hasattr(self, "engine"):
                self.last_drift_alarms = self.engine.drift_alarm()
                self.record_source_health()
                try:
                    await self.engine.shutdown_async()
                except Exception as e:
                    logger.warning(f"Browser shutdown error (ignoring): {e}")
        return results

    def scrape_new_batch(self, queries, seed_urls_map=None) -> dict:
        """Synchronous wrapper for scrape_new_batch_async."""
        return asyncio.run(self.scrape_new_batch_async(queries, seed_urls_map=seed_urls_map))

    def record_source_health(self, run_id: Optional[str] = None):
        """Persist per-platform run yield & dead/drift status into scraper_source_health."""
        engine = getattr(self, "engine", None)
        db = getattr(self, "db", None)
        if engine is None or db is None:
            return
        stats = getattr(engine, "_platform_stats", None) or {}
        if not stats:
            return
        dead = engine.dead_platforms() if hasattr(engine, "dead_platforms") else set()
        now = datetime.utcnow()
        try:
            col = db.get_collection("scraper_source_health")
            for platform, stat in stats.items():
                searched = stat.get("searched", 0)
                found = stat.get("found", 0)
                errors = stat.get("errors", 0)
                is_dead = platform.lower() in dead
                col.update_one(
                    {"platform": platform.lower()},
                    {"$set": {
                        "platform": platform.lower(),
                        "last_run_id": run_id,
                        "searched": searched,
                        "found": found,
                        "errors": errors,
                        "direct_refreshes": stat.get("direct_refreshes", 0),
                        "yield_rate": round(found / searched, 4) if searched else 0.0,
                        "status": "DEAD" if is_dead else "HEALTHY",
                        "updated_at": now,
                    }},
                    upsert=True,
                )
        except Exception as e:
            logger.debug(f"Could not write scraper_source_health: {e}")

    def scrape_new(self, query: str, seed_urls=None, expand_substitutes: bool = False):
        """Scrape a single new medicine.

        `seed_urls` are hand-collected product-page URLs for this medicine (the
        --url flag). They are the only way to add a brand whose product page
        exists but which no platform's search will rank — without them, that
        medicine never gets a first record, so it never gets a stored URL, so the
        PDP backfill that would rescue it can never fire.

        A seeded URL is not trusted blindly: the fetched page still has to clear
        the same relevance score and salt validation as a search result, so a
        wrong or stale URL is rejected rather than published as this medicine's
        price. Once the record exists, its URL is stored with the price row and
        every later sync re-fetches it automatically.
        """
        async def _run():
            try:
                return await self._process_medicine(
                    query, existing_med_id=None, force_clinical=True,
                    seed_urls=seed_urls, verify_dropped_substitutes=True,
                    expand_substitutes=expand_substitutes)
            finally:
                await self.engine.shutdown_async()

        return asyncio.run(_run())

    def sync_all(self, skip: int = 0, update_clinical: bool = False, reset: bool = False):
        """Iterate through the database and update prices/clinical data for existing medicines, with checkpoints."""
        if reset:
            self.reset_state()

        state = self.load_state()
        cursor_state = self.load_cursor()

        # The moving pointer now lives in CURSOR_FILE. Fall back to a legacy
        # current_index still embedded in STATE_FILE so an in-flight cycle from
        # the old format resumes cleanly on first run of this version.
        if cursor_state is not None:
            saved_index = cursor_state.get("current_index", 0)
            saved_completed = cursor_state.get("completed", False)
        elif state is not None:
            saved_index = state.get("current_index", 0)
            saved_completed = state.get("completed", False)
        else:
            saved_index = 0
            saved_completed = False

        should_resume = (
            state is not None
            and state.get("medicine_ids")
            and not saved_completed
            and not reset
        )

        if should_resume:
            logger.info("♻️ Automatically resuming incomplete sync cycle from checkpoint...")
            medicine_ids = state.get("medicine_ids", [])
            current_index = saved_index
            logger.info(f"Resuming at index {current_index} of {len(medicine_ids)} medicines.")
        else:
            if saved_completed:
                logger.info("♻️ Previous sync cycle was completed. Starting a new fresh crawl.")
            elif reset:
                logger.info("♻️ Reset requested. Starting a new fresh crawl.")
            else:
                logger.info("🆕 Starting fresh sync cycle.")

            logger.info(f"Querying all existing medicines from DB (skip={skip})...")
            cursor = self.medicines_col.find({}, {"_id": 1}).skip(skip)
            medicine_ids = [str(doc["_id"]) for doc in cursor]
            current_index = 0

            # Frozen id list — written ONCE here, never rewritten during the crawl.
            state = {
                "medicine_ids": medicine_ids,
                "completed": False,
                "skip": skip,
                "update_clinical": update_clinical
            }
            self.save_state(state)
            self.save_cursor(0)

        total_medicines = len(medicine_ids)
        logger.info(f"📊 {total_medicines - current_index} medicines remaining to sync in this cycle.")

        # Batch-fetch names for the remaining slice in ONE query, instead of a
        # find_one per medicine inside the loop. Names are small; hold them in
        # memory keyed by id string. State on disk still stores ids only.
        id_to_name = {}
        remaining_ids = medicine_ids[current_index:]
        if remaining_ids:
            object_ids = []
            for id_str in remaining_ids:
                try:
                    object_ids.append(ObjectId(id_str))
                except Exception as e:
                    logger.warning(f"Skipping malformed medicine id {id_str!r}: {e}")
            if object_ids:
                for doc in self.medicines_col.find(
                    {"_id": {"$in": object_ids}}, {"name": 1}
                ):
                    id_to_name[str(doc["_id"])] = doc.get("name")

        async def _run_loop():
            last_index = current_index
            try:
                for i in range(current_index, total_medicines):
                    med_id_str = medicine_ids[i]
                    try:
                        med_name = id_to_name.get(med_id_str)
                        if med_name:
                            logger.info(f"Syncing [{i + 1}/{total_medicines}]: {med_name}")
                            await self._process_medicine(
                                med_name,
                                existing_med_id=ObjectId(med_id_str),
                                force_clinical=update_clinical,
                            )
                            await asyncio.sleep(1)  # Be polite to servers
                        else:
                            # Doc vanished (deleted between cycle start and now) or
                            # has no name — nothing to sync, just advance.
                            logger.debug(f"No name for medicine id {med_id_str}; skipping.")
                    except Exception as e:
                        logger.error(f"Error syncing medicine ID {med_id_str}: {e}")

                    last_index = i + 1
                    # Cheap O(1) checkpoint every N items — not the whole id list.
                    if last_index % CHECKPOINT_EVERY == 0:
                        self.save_cursor(last_index)
            finally:
                # Always persist the exact pointer, even on crash/interrupt.
                self.save_cursor(last_index, completed=last_index >= total_medicines)
                # Print per-platform yield so a dead selector is obvious.
                logger.info("📈 Per-platform yield this run:\n%s", self.engine.yield_summary())
                # Escalate a whole-run zero-yield platform to a loud alarm so a
                # broken scraper cannot hide behind the others still working.
                self.last_drift_alarms = self.engine.drift_alarm()
                for _name, severity, msg in self.last_drift_alarms:
                    if severity == "DEAD":
                        logger.error("🚨 SELECTOR DRIFT: %s", msg)
                    else:
                        logger.warning("⚠️ %s", msg)
                # Tear down the shared Chromium exactly once, inside the live loop.
                try:
                    await self.engine.shutdown_async()
                except Exception as e:
                    logger.warning(f"Browser shutdown error (ignoring): {e}")

        asyncio.run(_run_loop())

        final_cursor = self.load_cursor() or {}
        if final_cursor.get("current_index", 0) >= total_medicines:
            self.save_cursor(total_medicines, completed=True)
            logger.info("🏁 Sync cycle completed successfully! Next run will start from the beginning.")

    def sync_claimed_batch(self, medicine_ids, run_id: str, update_clinical: bool = False) -> dict:
        """Consume claimed IDs lazily, keeping one browser alive for the run.

        The scheduled runner supplies an iterator that claims only the next item,
        so waiting items cannot lose their leases during a long batch.
        """
        from db_queue import update_heartbeat, mark_sync_failure, is_storage_quota_error

        logger.info("Syncing claimed medicines for run %s...", run_id)
        
        success_count = 0
        failure_count = 0

        async def _run_batch():
            nonlocal success_count, failure_count
            try:
                for i, raw_id in enumerate(medicine_ids):
                    med_id = ObjectId(raw_id) if isinstance(raw_id, str) else raw_id
                    doc = self.medicines_col.find_one({"_id": med_id}, {"name": 1})
                    med_name = doc.get("name") if doc else None
                    if not med_name:
                        logger.warning(f"Medicine {med_id} has no name in DB; marking failed.")
                        mark_sync_failure(self.db, med_id, run_id, "MEDICINE_NAME_NOT_FOUND")
                        failure_count += 1
                        continue
                        
                    logger.info(f"Syncing [{i + 1}]: {med_name}")
                    update_heartbeat(self.db, med_id, run_id)
                    
                    try:
                        ok = await self._process_medicine(med_name, existing_med_id=med_id, force_clinical=update_clinical, run_id=run_id)
                        if ok:
                            success_count += 1
                        else:
                            mark_sync_failure(self.db, med_id, run_id, "NO_VALID_MATCHES_SALT_CHECK")
                            failure_count += 1
                    except Exception as e:
                        if is_storage_quota_error(e):
                            raise
                        logger.exception(f"Error syncing {med_name}: {e}")
                        mark_sync_failure(self.db, med_id, run_id, str(e))
                        failure_count += 1
                        
                    await asyncio.sleep(1)
            finally:
                self.last_drift_alarms = self.engine.drift_alarm()
                self.record_source_health(run_id=run_id)
                try:
                    await self.engine.shutdown_async()
                except Exception as e:
                    logger.warning(f"Browser shutdown error (ignoring): {e}")

        asyncio.run(_run_batch())
        return {"total": success_count + failure_count, "success": success_count, "failed": failure_count}

    def close(self):
        self.engine.close()
        self.clinical_fetcher.close()
        self.client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Unified MedSave Scraper and Sync Tool")
    parser.add_argument("--scrape", type=str, help="Name of a new medicine to scrape and add to DB")
    parser.add_argument("--sync-all", action="store_true", help="Sync existing medicines in the DB")
    parser.add_argument("--update-clinical", action="store_true", help="When syncing, also force re-fetch of clinical data")
    parser.add_argument("--skip", type=int, default=0, help="Number of medicines to skip (for --sync-all)")
    parser.add_argument("--reset", action="store_true", help="Reset crawler state and start fresh")
    parser.add_argument("--ensure-indexes", action="store_true",
                        help="Idempotently create the price_history index, then exit (safe to re-run)")
    parser.add_argument("--seed-url", action="append", metavar="MEDICINE=URL",
                        help="Seed a known product URL so future syncs can fetch "
                             "that platform directly when its search cannot find "
                             "the brand. Repeatable. Platform is inferred from the "
                             "URL host. Example: --seed-url 'Pactol 650=https://www.netmeds.com/product/...'")
    parser.add_argument("--url", action="append", metavar="URL",
                        help="With --scrape: a known product-page URL for this "
                             "medicine. Repeatable, one per pharmacy. Use it for "
                             "a brand no platform's search will surface — the "
                             "page is fetched directly and still has to pass the "
                             "same relevance and salt checks as a search result. "
                             "Platform is inferred from the URL host. Example: "
                             "--scrape 'Tearday Plus' --url 'https://www.netmeds.com/...'")
    parser.add_argument("--dry-run", action="store_true",
                        help="With --seed-url: validate and print what WOULD be "
                             "written, without touching the database")
    parser.add_argument("--expand-substitutes", action="store_true",
                        help="With --scrape: immediately scrape and insert salt-verified "
                             "alternative brands discovered during search")

    args = parser.parse_args()

    if args.seed_url:
        scraper = ScrapeAndSync()
        try:
            scraper.seed_urls(args.seed_url, dry_run=args.dry_run)
        finally:
            scraper.close()
        sys.exit(0)

    if not args.scrape and not args.sync_all and not args.ensure_indexes:
        parser.print_help()
        sys.exit(1)

    scraper = ScrapeAndSync()
    try:
        if args.ensure_indexes:
            scraper.ensure_indexes()
        elif args.scrape:
            scraper.scrape_new(
                args.scrape,
                seed_urls=args.url,
                expand_substitutes=args.expand_substitutes,
            )
        elif args.sync_all:
            scraper.sync_all(
                skip=args.skip,
                update_clinical=args.update_clinical,
                reset=args.reset
            )
    finally:
        scraper.close()
