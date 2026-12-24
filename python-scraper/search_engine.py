import asyncio
import logging
import re
import sys
import time
from typing import List, Dict, Optional, Set, Tuple

# Set Windows specific loop policy to avoid "I/O operation on closed pipe" errors
if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

logger = logging.getLogger(__name__)


_PACK_COUNT_RE = re.compile(
    r'(?:strip|pack|box|bottle|tube|jar|vial|sachet|blister)s?\s+of\s+'
    r'(\d+(?:\.\d+)?)\s*(tablets?|tabs?|capsules?|caps?|ml|l|gm|g|sachets?|vials?|units?)?\b'
    r'|(\d+)\s*(?:strip|strips)\b'
    r"|(\d+)'s\b"
    r'|(\d+)s\b'
    r'|\b(1)\s+(?:tablet|tab|capsule|cap)\b',
    re.IGNORECASE,
)

# When stripping pack descriptors before dosage extraction, keep volume/weight tokens
# (30gm, 100ml) so queries like "canesten cream 30gm" still match "Tube Of 30Gm Cream".
# Do NOT strip "1 tablet/capsule" here so 1mg drugs written without "mg" (e.g. "Pangraf 1 Capsule") keep "1".
_PACK_DOSE_STRIP_RE = re.compile(
    r'(?:strip|pack|box|bottle|tube|jar|vial|ampoule|sachet|blister)s?\s+of\s+'
    r'\d+(?:\.\d+)?(?!\s*(?:mg|mcg|ml|l|gm|g)\b)'
    r'(?:\s*(?:tablets?|tabs?|capsules?|caps?|sachets?|vials?|ampoules?|units?|powder))?\b'
    r'|(\d+)\s*(?:strip|strips)\b'
    r"|(\d+)'s\b"
    r'|(\d+)s\b',
    re.IGNORECASE,
)

# Strip trailing pack counts positioned after a form word (e.g. Truemeds "Asthalin Rotacaps 60")
# without touching leading strengths ("Cabgolin 0.5 Tablet").
_TRAILING_FORM_COUNT_RE = re.compile(
    r'(\b(?:tablet|tab|capsule|cap|rotacap|respule|sachet|vial|inhaler|syringe|pen)s?)\s+\d+$',
    re.IGNORECASE,
)

_BRAND_FILLER_WORDS = frozenset({
    'of', 'in', 'for', 'with', 'to', 'and',
    'dry', 'vial', 'vials', 'strip', 'strips', 'pack', 'packs',
    'box', 'bottle', 'tube', 'jar', 'blister', 'ampoule', 'ampoules',
    'sachet', 'sachets', 'powder', 'tablet', 'tablets', 'tab', 'tabs',
    'capsule', 'capsules', 'cap', 'caps', 'unit', 'units',
    'rotacap', 'rotacaps', 'respule', 'respules', 'inhaler', 'inhalers',
    'syringe', 'syringes', 'pen', 'pens', 'cartridge', 'cartridges',
})

# Formulation/audience variant modifiers that differentiate distinct SKUs when
# omitted from the query (e.g. "Montair LC Kid" vs plain "Montair LC",
# "Glycomet-GP 2 Forte" vs plain "Glycomet-GP 2", "Shelcal HD" vs "Shelcal 500").
_VARIANT_MODIFIERS = frozenset({
    'kid', 'kids', 'forte', 'hd', 'star', 'si', 'in', 'a',
    'sr', 'pr', 'cr', 'xl', 'dt', 'junior', 'paed', 'ds', 'plus', 'h', 'd',
})

_PACKAGING_IN_RE = re.compile(
    r'(?:^|\s)in\s+(?:'
    r'a|an|the|'
    r'\d+(?:\.\d+)?\s*(?:ml|l|gm|g|\'?s|s)(?:\s+(?:of|strip|strips|bottle|bottles|tube|tubes|box|vial|vials|pack|packs|blister|jar|sachet|tablet|tablets|capsule|capsules)s?)?\b|'
    r'\d+(?:\.\d+)?\s+(?:of|strip|strips|bottle|bottles|tube|tubes|box|vial|vials|pack|packs|blister|jar|sachet|tablet|tablets|capsule|capsules)\b|'
    r'(?:strip|bottle|tube|box|vial|dry|pack|blister|jar|sachet)s?\b'
    r')',
    re.IGNORECASE,
)

_SLASH_UNIT_RE = re.compile(
    r'(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\s*(mg|ml|gm|mcg|iu|g|%)',
    re.IGNORECASE,
)


def _propagate_slash_units(text: str) -> str:
    """Propagate trailing unit in slash pairs (e.g. '49/51mg' -> '49mg/51mg') without altering '2/1000'."""
    for _ in range(3):
        updated = _SLASH_UNIT_RE.sub(r'\1\3/\2\3', text)
        if updated == text:
            break
        text = updated
    return text


def _extract_variant_modifiers(text: str) -> Set[str]:
    """Extract formulation/audience variant tokens from a medicine title, ignoring packaging 'in strip' etc."""
    cleaned = _PACKAGING_IN_RE.sub(' ', (text or '').lower())
    tokens = re.findall(r'[a-z]+', cleaned)
    return {t for t in tokens if t in _VARIANT_MODIFIERS}

_SINGLE_UNIT_PACK_FORMS = (
    r'tablets?|tabs?|capsules?|caps?|respules?|rotacaps?|sachets?|ampoules?|'
    r'suppositor(?:y|ies)|lozenges?|pessar(?:y|ies)|patch(?:es)?|vials?|syringes?|pens?'
)

_COMBO_PACK_RE = re.compile(
    rf'\b(?:combo\s+pack|combo\s+of|pack\s+of\s+\d+(?!\s+(?:{_SINGLE_UNIT_PACK_FORMS})\b)|buy\s+\d+\s+get)\b',
    re.IGNORECASE,
)

_PLURAL_PACK_RE = re.compile(
    r'(?:\(\s*)?(\d+)\s*(tablets|tabs|capsules|caps|sachets|vials|units)\b(?:\s*\))?',
    re.IGNORECASE,
)

_PACK_STRIP_TOKEN_RE = re.compile(
    r'^(?:strip|strips|pack|of|\d+\'?s|\d+\s*(?:sachets|vials|strips))$',
    re.IGNORECASE,
)


def _extract_pack_spec(text: str, query_dose_vals: Optional[set] = None) -> Optional[Tuple[float, str]]:
    """
    Extract canonical (quantity, unit_kind) packaging spec from a product title
    or pack_size string, e.g. 'Strip of 15 Tablets' -> (15.0, 'count'),
    '100 ml' -> (100.0, 'volume'). Avoids mistaking singular strength+form
    titles like 'Dolo 650 Tablet' for a pack of 650.
    """
    if not text:
        return None
    low = text.lower()
    m = _PACK_COUNT_RE.search(low)
    if m:
        num_str = m.group(1) or m.group(3) or m.group(4) or m.group(5) or m.group(6)
        unit = (m.group(2) or '').lower()
        if num_str:
            qty = float(num_str)
            if unit in ('ml', 'l'):
                return (qty * 1000.0 if unit == 'l' else qty, 'volume')
            if unit in ('gm', 'g'):
                return (qty, 'weight')
            return (qty, 'count')

    for pm in _PLURAL_PACK_RE.finditer(low):
        qty_str = pm.group(1)
        qty = float(qty_str)
        # Skip values like "500 Tablets" when 500 is a dosage strength (or > 100 unless parenthesized)
        if query_dose_vals and qty_str in query_dose_vals:
            continue
        in_parens = pm.group(0).startswith('(')
        if in_parens or qty <= 60:
            return (qty, 'count')

    m_vol = re.search(r'(\d+(?:\.\d+)?)\s*(ml|l)\b', low)
    if m_vol:
        qty = float(m_vol.group(1))
        unit = m_vol.group(2)
        return (qty * 1000.0 if unit == 'l' else qty, 'volume')
    return None


def compute_relevance_score(query: str, result_name: str, result_pack_size: str = "") -> float:
    """
    Score how well a result matches the search query. Returns 0.0 to 1.0.

    Considers:
    1. Brand words (first word required; secondary words rewarded/penalized)
    2. All dosages in the query (exact match on every strength, with unit check)
    3. Form match / wrong-form penalties (injection, syrup, etc.)
    4. Pack size & unit compatibility (tablets/capsules/ml, unit-vs-strip tie-break)
    """
    query_lower = query.lower().strip()
    name_lower = result_name.lower().strip()
    pack_lower = (result_pack_size or "").lower().strip()
    combined_result = f"{name_lower} {pack_lower}".strip()

    score = 0.0

    # --- Step 1: Extract components from query & result ---
    # Strip explicit count-pack phrases before extracting strengths so e.g.
    # "Strip of 10 Tablets" does not pollute dosage tokens with "10", while keeping "30gm"/"100ml".
    query_for_dose = _propagate_slash_units(
        _TRAILING_FORM_COUNT_RE.sub(r'\1', _PACK_DOSE_STRIP_RE.sub(' ', query_lower))
    )
    name_for_dose = _propagate_slash_units(
        _TRAILING_FORM_COUNT_RE.sub(r'\1', _PACK_DOSE_STRIP_RE.sub(' ', name_lower))
    )

    dosage_pattern = re.compile(r'(\d+\.?\d*)\s*(mg|ml|gm|mcg|iu|g|%)?', re.IGNORECASE)
    query_dosages = dosage_pattern.findall(query_for_dose)
    result_dosages = dosage_pattern.findall(name_for_dose)
    # Also inspect pack_size for volume/weight pack doses (e.g. "tube of 60 gm")
    if pack_lower:
        for p_val, p_unit in dosage_pattern.findall(pack_lower):
            if p_unit and p_unit.lower() in ('ml', 'gm', 'g'):
                result_dosages.append((p_val, p_unit))

    # Extract brand name (non-dosage, non-pack-descriptor words; split hyphens like "kep-ls").
    brand_words = [
        w for w in re.sub(r'[-/]+', ' ', query_lower).split()
        if not re.match(r'^\d+\.?\d*(mg|ml|gm|mcg|iu|g|%)?$', w, re.IGNORECASE)
        and not _PACK_STRIP_TOKEN_RE.match(w)
    ]

    # --- Step 2: Brand name match ---
    if brand_words:
        first_word = brand_words[0]
        first_found = bool(re.search(rf'(?<![a-z0-9]){re.escape(first_word)}(?![a-z0-9])', name_lower))
        if not first_found:
            score -= 1.0
        else:
            score += 0.5

        for word in brand_words[1:]:
            if len(word) <= 2:
                found_word = bool(re.search(rf'(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])', name_lower))
            else:
                found_word = word in name_lower
                if not found_word and word.endswith('s') and len(word) > 4:
                    found_word = word[:-1] in name_lower
                elif not found_word and len(word) > 3:
                    found_word = f"{word}s" in name_lower
            if found_word:
                score += 0.2
            elif word not in _BRAND_FILLER_WORDS:
                # Avoid penalizing concise catalog names when verbose packaging
                # filler ("dry", "vial", "of", "powder", "for", "tablet") is omitted.
                score -= 0.2

        # An explicit single-letter suffix is part of the medicine brand.
        # A multi-letter variant or an unsuffixed product must not replace it.
        if len(brand_words) >= 2 and len(brand_words[1]) == 1 and brand_words[1].isalpha():
            variant = brand_words[1]
            if not re.search(rf'(?<![a-z0-9]){re.escape(first_word)}[-\s]+{re.escape(variant)}(?![a-z0-9])',
                             name_lower):
                return 0.0

    # --- Step 3: Multi-dosage match (checks ALL strengths in query & rejects extra combo strengths) ---
    if query_dosages:
        def _dose_equal(a: str, b: str) -> bool:
            try:
                return abs(float(a) - float(b)) < 1e-6
            except ValueError:
                return a == b

        matched_doses = 0
        for q_val, q_unit in query_dosages:
            q_u = (q_unit or '').lower()
            found_this = False
            for rd_val, rd_unit in result_dosages:
                if _dose_equal(rd_val, q_val):
                    r_u = (rd_unit or '').lower()
                    if q_u and r_u and q_u != r_u:
                        continue
                    found_this = True
                    break
            if found_this:
                matched_doses += 1

        if matched_doses == len(query_dosages):
            score += 0.4
        elif matched_doses > 0:
            # Combination/strength partially matches (e.g. 500 matches, 125 missing)
            score -= 0.35
        else:
            score -= 0.5

        # Penalize extra unmatched active pharmaceutical strengths in result
        # (e.g. query "Pan 40" vs combo "Jusgo Pan 75 mg/40 mg Tablet"), OR when
        # none of the query's strengths matched yet the result specifies an
        # explicit numeric strength (e.g. "Pangraf 0.5 Capsule" for "Pangraf 1mg").
        query_val_list = [qv for qv, _ in query_dosages]
        unmatched_active_vals = []
        has_wrong_strength_on_zero_match = False
        for rd_val, rd_unit in result_dosages:
            ru_low = (rd_unit or '').lower()
            is_matched_val = any(_dose_equal(rd_val, qv) for qv in query_val_list)
            if not is_matched_val:
                if ru_low in ('mg', 'mcg', 'iu'):
                    try:
                        unmatched_active_vals.append(float(rd_val))
                    except ValueError:
                        pass
                if matched_doses == 0 and ru_low in ('', 'mg', 'mcg', 'iu'):
                    has_wrong_strength_on_zero_match = True

        extra_strength_penalized = False
        if unmatched_active_vals:
            # Allow antibiotic total-strength combos like 625 == 500mg + 125mg or 100 == 49+51mg
            explained_by_sum = False
            if len(unmatched_active_vals) >= 2:
                total_unmatched = sum(unmatched_active_vals)
                for qv in query_val_list:
                    try:
                        if abs(float(qv) - total_unmatched) < 1e-6:
                            explained_by_sum = True
                            break
                    except ValueError:
                        pass
            if not explained_by_sum:
                score -= 1.15
                extra_strength_penalized = True

        if not extra_strength_penalized and matched_doses == 0 and has_wrong_strength_on_zero_match:
            score -= 1.15

    # --- Step 4: Form mismatch & unintended combo-pack penalty ---
    query_forms = (
        'tablet', 'tab', 'capsule', 'cap', 'rotacap', 'respule', 'inhaler',
        'syrup', 'injection', 'inj', 'syringe', 'pen', 'vial',
        'drops', 'cream', 'gel', 'ointment', 'suspension', 'solution', 'powder', 'spray',
    )
    form_family = {
        'tablet': 'tablet', 'tab': 'tablet',
        'capsule': 'capsule', 'cap': 'capsule',
        'rotacap': 'rotacap',
        'respule': 'respule',
        'inhaler': 'inhaler',
        'injection': 'injection', 'inj': 'injection', 'vial': 'injection', 'syringe': 'injection',
        'pen': 'pen',
        'syrup': 'syrup',
        'suspension': 'suspension',
        'drops': 'drops',
        'solution': 'solution',
        'cream': 'cream',
        'gel': 'gel',
        'ointment': 'ointment',
        'powder': 'powder',
        'spray': 'spray',
    }
    query_form = None
    result_form = None

    for form in query_forms:
        if re.search(rf'\b{re.escape(form)}s?\b', query_lower):
            query_form = form
            break

    q_fam = form_family.get(query_form) if query_form else None

    if query_form and re.search(rf'\b{re.escape(query_form)}s?\b', combined_result):
        result_form = query_form
    else:
        for form in query_forms:
            if re.search(rf'\b{re.escape(form)}s?\b', combined_result):
                if q_fam and form_family.get(form) == q_fam:
                    result_form = form
                    break
                if result_form is None:
                    result_form = form

    r_fam = form_family.get(result_form) if result_form else None
    injection_forms = {'injection', 'inj', 'vial', 'syringe', 'pen'}
    compatible_pairs = {frozenset({'drops', 'solution'})}
    mild_compatible_pairs = {frozenset({'pen', 'injection'})}
    mild_form_penalty = 0.0

    if q_fam and r_fam and q_fam != r_fam:
        pair = frozenset({q_fam, r_fam})
        if pair in mild_compatible_pairs:
            mild_form_penalty = 0.25
        elif pair not in compatible_pairs:
            score -= 0.95
    elif result_form in injection_forms and query_form not in injection_forms:
        score -= 0.6
    elif result_form in {'syrup', 'drops', 'cream', 'gel', 'ointment', 'suspension', 'solution', 'powder', 'spray'} and query_form != result_form:
        if not (q_fam and r_fam and frozenset({q_fam, r_fam}) in (compatible_pairs | mild_compatible_pairs)):
            score -= 0.3

    if _COMBO_PACK_RE.search(combined_result) and not any(tok in query_lower for tok in ('combo', 'kit', '&', '+')):
        score -= 0.95

    # --- Step 5: Pack size & unit-vs-strip check ---
    query_dose_vals = {qv for qv, _ in query_dosages}
    q_pack = _extract_pack_spec(query_lower, query_dose_vals)
    r_pack = _extract_pack_spec(combined_result, query_dose_vals)
    if q_pack and r_pack:
        q_qty, q_u = q_pack
        r_qty, r_u = r_pack
        if q_u == r_u:
            if abs(q_qty - r_qty) < 1e-6:
                score += 0.15
            else:
                ratio = max(q_qty, r_qty) / max(min(q_qty, r_qty), 1e-6)
                score -= 0.45 if ratio >= 5.0 else 0.25
        else:
            score -= 0.25
    elif r_pack and not q_pack:
        r_qty, r_u = r_pack
        # Slightly prefer multi-unit strips over loose single tablet/capsule listings
        if r_u == 'count' and abs(r_qty - 1.0) < 1e-6 and re.search(r'\b1\s*(?:tablet|tab|capsule|cap)\b', combined_result):
            score -= 0.1

    clamped = max(0.0, min(1.0, score))
    if mild_form_penalty and clamped > 0.0:
        clamped = max(0.0, clamped - mild_form_penalty)

    # --- Step 6: Unrequested variant modifier tie-breaker ---
    # Applied after upper clamp so plain SKUs (1.00) strictly beat variants like
    # "Montair Lc Kid", "Azithral Si", "Glycomet Gp Forte", "Shelcal HD", even when
    # base brand+dose hits push raw score > 1.0, while single-option SKUs such as
    # "Glycomet-GP 2 Tablet PR" or "Tofajak-IN" remain above the 0.2 keep cutoff.
    unrequested_mods = _extract_variant_modifiers(name_lower) - _extract_variant_modifiers(query_lower)
    if unrequested_mods and clamped > 0.0:
        clamped = max(0.0, clamped - 0.18)

    return round(clamped, 4)


def pick_best_per_platform(query: str, results: List[Dict]) -> List[Dict]:
    """
    From all results, pick the single best-matching result per platform.
    Uses relevance scoring to find the most accurate match.
    """
    scored = []
    for r in results:
        score = compute_relevance_score(query, r['name'], r.get('pack_size', '') or '')
        in_stock_rank = 1 if r.get('in_stock', True) else 0
        has_pack_rank = 1 if (r.get('pack_size') or '').strip() else 0
        rank_key = (round(score, 6), in_stock_rank, has_pack_rank)
        scored.append((score, rank_key, r))

    # Group by platform, pick highest-ranked result per platform
    best_per_platform = {}
    for score, rank_key, r in scored:
        platform = r['platform']
        if platform not in best_per_platform or rank_key > best_per_platform[platform][1]:
            best_per_platform[platform] = (score, rank_key, r)

    # Filter out results with very low relevance (< 0.2), avoiding float epsilon drops
    filtered = []
    for platform, (score, _, r) in best_per_platform.items():
        if round(score, 4) >= 0.2:
            r['match_percentage'] = round(score * 100)
            filtered.append(r)
            logger.info(f"[{platform}] Best match: '{r['name']}' (score: {score:.2f})")
        else:
            logger.warning(f"[{platform}] Dropped '{r['name']}' — irrelevant (score: {score:.2f})")

    return filtered


class UnifiedSearchEngine:
    """
    Master controller that orchestrates searches across multiple pharmacy platforms.
    Now includes intelligent relevance scoring to filter irrelevant results.
    """
    
    def __init__(self, delay: float = 1.0):
        # Lazy imports allow relevance/unit utilities to be imported cleanly
        # in lightweight environments without browser/HTML parser dependencies.
        from scrapers.pharmeasy import PharmEasyScraper
        from scrapers.amazon_pharmacy import AmazonPharmacyScraper
        from scrapers.onemg_search import OneMgSearchScraper
        from scrapers.apollo import ApolloScraper
        from scrapers.netmeds_search import NetmedsSearchScraper
        from scrapers.truemeds import TruemedsScraper
        from scrapers.platinumrx import PlatinumRxScraper
        from scrapers.medplus import MedplusScraper
        from scrapers.config import SCRAPER_CONFIG

        self._config = SCRAPER_CONFIG
        self.scrapers = [
            PharmEasyScraper(delay=delay),
            AmazonPharmacyScraper(delay=delay),
            OneMgSearchScraper(delay=delay),
            ApolloScraper(delay=delay),
            NetmedsSearchScraper(delay=delay),
            TruemedsScraper(delay=delay),
            PlatinumRxScraper(delay=delay),
            MedplusScraper(delay=delay)
        ]
        # Per-platform yield tracking: name -> {"searched": int, "found": int, "errors": int, "consecutive_empty": int}
        self._platform_stats: Dict[str, Dict[str, int]] = {}

    def record_direct_refresh(self, platform: str):
        stat = self._platform_stats.setdefault(
            platform, {"searched": 0, "found": 0, "errors": 0, "consecutive_empty": 0})
        stat["direct_refreshes"] = stat.get("direct_refreshes", 0) + 1

    async def _search_platform(self, scraper, query: str, http_first=False) -> List[Dict]:
        """Run search for a single platform asynchronously."""
        name = scraper.platform_name
        had_error = False
        try:
            # Hard per-platform ceiling: a platform that connects but never
            # responds must not stall the whole gather() batch (and, in
            # --sync-all, the entire crawl). On timeout treat it as a 0-hit
            # search so the drift alarm still counts the query.
            results = []
            http_search = getattr(scraper, "search_http_async", None) if http_first else None
            if http_search:
                try:
                    candidates = await asyncio.wait_for(http_search(query), timeout=9)
                    from medicine_identity import parse_identity, is_same_medicine
                    best = pick_best_per_platform(query, candidates)
                    if any(is_same_medicine(parse_identity(query), parse_identity(r["name"]))
                           and float(r.get("sale_price") or 0) > 0 for r in best):
                        results = candidates
                        logger.info("[%s] HTTP search matched; browser skipped.", name)
                except Exception as exc:
                    logger.debug("[%s] HTTP search unavailable: %s", name, exc)
            if not results:
                results = await asyncio.wait_for(
                    scraper.search_async(query),
                    timeout=self._config["per_platform_timeout_s"],
                )
            logger.info(f"[{name}] Found {len(results)} raw results.")
        except asyncio.TimeoutError:
            had_error = True
            logger.warning(
                f"[{name}] Timed out after "
                f"{self._config['per_platform_timeout_s']}s — skipping this "
                f"platform for '{query}'.")
            results = []
        except Exception as e:
            had_error = True
            logger.error(f"[{name}] Error: {e}")
            results = []

        # Record yield — turns silent selector drift into a visible signal.
        stat = self._platform_stats.setdefault(
            name, {"searched": 0, "found": 0, "errors": 0, "consecutive_empty": 0}
        )
        stat["searched"] += 1
        stat["found"] += len(results)
        if had_error:
            stat["errors"] += 1
        if results:
            stat["consecutive_empty"] = 0
        else:
            stat["consecutive_empty"] += 1
        return results

    def dead_platforms(self, min_queries: int = 5) -> Set[str]:
        """
        Return lowercase platform names that appear broken/blocked in this run:
        either 0 hits across >= min_queries searches, or >= 3 consecutive errors
        with 0 total hits. Used by sync_and_scrape/db_queue to avoid marking a
        broken platform's existing catalog prices as delisted.
        """
        dead = set()
        for name, stat in self._platform_stats.items():
            searched = stat.get("searched", 0)
            found = stat.get("found", 0)
            errors = stat.get("errors", 0)
            if found == 0 and (searched >= min_queries or errors >= 3):
                dead.add(name.lower())
        return dead

    def yield_summary(self) -> str:
        """One-line per-platform yield summary (queries vs hits)."""
        lines = []
        for name, stat in sorted(self._platform_stats.items()):
            searched = stat["searched"]
            hit_rate = (stat["found"] / searched * 100.0) if searched else 0.0
            lines.append(
                f"  {name:<12} {stat['found']:>4} hits / {searched:>4} queries "
                f"({hit_rate:5.1f}% avg yield), {stat.get('direct_refreshes', 0)} direct refreshes"
            )
        if not lines:
            return "  (no searches recorded)"
        return "\n".join(lines)

    def drift_alarm(self, min_queries: int = 20, soft_rate: float = 0.10):
        """Flag platforms whose selectors/API most likely broke this run.

        A platform that ran a meaningful number of queries but returned ZERO hits
        across ALL of them is almost never "genuinely no products" — it is selector
        drift, an API/schema change, or an IP block. Silent, that failure hides
        behind the other seven platforms still returning data; the price grid just
        quietly loses a column. This turns it into an explicit signal.

        Returns a list of (name, severity, message):
          * "DEAD" — searched >= min_queries, found 0. Almost certainly broken.
          * "LOW"  — searched >= min_queries, yield < soft_rate. Possible partial
                     drift (e.g. only one of several selectors still matches).
        Platforms with too few queries to judge are skipped.
        """
        alarms = []
        for name, stat in sorted(self._platform_stats.items()):
            searched = stat["searched"]
            found = stat["found"]
            if searched < min_queries:
                continue  # not enough signal to distinguish drift from "no match"
            if found == 0:
                alarms.append((name, "DEAD",
                    f"[{name}] 0 hits across {searched} queries — selector/API "
                    f"almost certainly BROKEN (drift/schema-change/block). "
                    f"Investigate this scraper."))
            elif found / searched < soft_rate:
                alarms.append((name, "LOW",
                    f"[{name}] only {found} hits across {searched} queries "
                    f"({found / searched * 100:.1f}% yield) — far below peers; "
                    f"possible partial selector drift."))
        return alarms

    async def search_all_async(self, query: str) -> List[Dict]:
        """
        Search across all platforms concurrently.
        Returns ALL results (unfiltered) — caller decides how to filter.
        """
        tasks = [self._search_platform(scraper, query) for scraper in self.scrapers]
        
        logger.info(f"Starting concurrent search for '{query}' across {len(self.scrapers)} platforms...")
        results_lists = await asyncio.gather(*tasks, return_exceptions=True)
        
        # Flatten results and filter out exceptions
        all_results = []
        for res in results_lists:
            if isinstance(res, list):
                all_results.extend(res)
            elif isinstance(res, Exception):
                logger.error(f"Platform search failed: {res}")

        return all_results

    async def search_selected_async(self, query: str, scrapers: List, http_first=False) -> List[Dict]:
        """
        Search a SUBSET of platforms concurrently with `query`. Used for the
        exact-brand second pass: a platform that ranked the exact brand below a
        multiword query ("Pactol 650" returns only substitutes) often surfaces it
        for the bare brand ("Pactol"). We retry ONLY the platforms that returned
        nothing relevant, so the extra requests are bounded to actual misses.
        Returns ALL raw results (unfiltered) — caller re-filters the merged set.
        """
        if not scrapers:
            return []
        tasks = [self._search_platform(scraper, query, http_first=http_first) for scraper in scrapers]
        logger.info(
            f"Exact-brand retry for '{query}' across "
            f"{len(scrapers)} platform(s): "
            f"{', '.join(s.platform_name for s in scrapers)}")
        results_lists = await asyncio.gather(*tasks, return_exceptions=True)
        all_results = []
        for res in results_lists:
            if isinstance(res, list):
                all_results.extend(res)
            elif isinstance(res, Exception):
                logger.error(f"Retry platform search failed: {res}")
        return all_results

    def search(self, query: str) -> List[Dict]:
        """Synchronous wrapper for searching all platforms."""
        try:
            return asyncio.run(self.search_all_async(query))
        except Exception as e:
            logger.error(f"Search failed: {e}")
            return []
            
    async def search_1mg_async(self, query: str) -> List[Dict]:
        """Asynchronous search specifically for 1mg."""
        onemg_scraper = next((s for s in self.scrapers if s.platform_name == '1mg'), None)
        if not onemg_scraper:
            return []
        results = await onemg_scraper.search_async(query)
        # We don't stop the scraper here, because it might be reused by the next async call
        return results

    def search_1mg(self, query: str) -> List[Dict]:
        """Synchronous search specifically for 1mg (used for salt validation)."""
        try:
            return asyncio.run(self.search_1mg_async(query))
        except Exception as e:
            logger.error(f"1mg search failed: {e}")
            return []
        
    def close(self):
        """Close all scraper sessions."""
        for scraper in self.scrapers:
            try:
                scraper.close()
            except Exception:
                pass

    async def shutdown_async(self):
        """
        Tear down the process-wide shared Chromium. Call ONCE per run, from
        inside a live event loop (e.g. a `finally` in the sync loop) — this is
        what prevents the old 'I/O operation on closed pipe' errors.
        """
        # Release each scraper's cached context first, then the shared browser.
        for scraper in self.scrapers:
            stop = getattr(scraper, "stop", None)
            if stop:
                try:
                    await stop()
                except Exception as e:
                    logger.debug(f"scraper stop ignored: {e}")
        from scrapers import browser_manager
        await browser_manager.shutdown()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
    
    query = "Dolo 650" if len(sys.argv) == 1 else sys.argv[1]
    
    engine = UnifiedSearchEngine()
    print(f"\n{'='*60}")
    print(f"Searching all platforms for: '{query}'")
    print(f"{'='*60}\n")
    
    try:
        raw_results = engine.search(query)
        # Apply smart filtering
        best_results = pick_best_per_platform(query, raw_results)
    finally:
        engine.close()
        time.sleep(0.5)
    
    print(f"\n{'='*60}")
    print(f"Total Relevant Results: {len(best_results)}")
    print(f"{'='*60}")
    
    # Sort by price
    best_results.sort(key=lambda x: x['sale_price'] if x['sale_price'] > 0 else 99999)
    
    for i, r in enumerate(best_results):
        name = r['name'].replace('\u20b9', 'Rs.').replace('₹', 'Rs.')
        pack = r.get('pack_size', '').replace('\u20b9', 'Rs.').replace('₹', 'Rs.')
        
        print(f"{i+1}. [{r['platform'].upper()}] {name}")
        print(f"   Price: Rs.{r['sale_price']} (MRP: Rs.{r['mrp']}) | Pack: {pack}")
        print(f"   URL: {r['url']}\n")
