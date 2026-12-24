"""
Standalone worker for MEDSAVE.vendor_salt_queue (zero LLM/Groq calls).

Claims pending vendor medicine salt lookups queued by MedisaathiVendorPortal,
scrapes real Indian pharmacy sites (either full Playwright+HTTP via ScrapeAndSync
or fast pure-HTTP via --http-only), validates compositions with _salt_is_molecular,
persists clean clinical + pack metadata into MEDSAVE.medicines, and updates
MEDSAVE.vendor_salt_queue per the shared contract.
"""

import argparse
import asyncio
import logging
import os
import re
import sys
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from pymongo import MongoClient, ReturnDocument

from medicine_identity import (
    _normalize_salt_key,
    _salt_is_molecular,
    _strip_composition_doses,
    brand_prefix,
    is_same_medicine,
    parse_identity,
)

logger = logging.getLogger(__name__)

MAX_QUEUE_ATTEMPTS = 5
DEFAULT_LIMIT = 20
CLAIM_LEASE_MINUTES = 15
# Claims created before last_attempt_at was recorded can still have a
# claimed_at timestamp or requeue counter.
CLAIM_ORDER = [
    ("last_attempt_at", 1), ("claimed_at", 1), ("requeue_count", 1),
    ("created_at", 1), ("hit_count", -1), ("_id", 1),
]
ITEM_TIMEOUT_SECONDS = 180


def is_valid_resolved_salt(salt: Optional[str]) -> bool:
    """Return True only when salt is a clean molecular composition (never prose)."""
    if not salt or not isinstance(salt, str):
        return False
    cleaned = salt.strip()
    if not cleaned:
        return False
    norm = _normalize_salt_key(cleaned)
    if not norm or not _salt_is_molecular(norm):
        return False
    return _salt_is_molecular(_strip_composition_doses(cleaned))


class _OneMgHttpScraper:
    """Pure-HTTP adapter around OneMgSearchScraper (never boots Chromium)."""

    platform_name = "1mg"

    def __init__(self, delay: float = 0.5):
        from scrapers.onemg_search import OneMgSearchScraper

        self._inner = OneMgSearchScraper(delay=delay)

    async def search_async(self, query: str) -> List[Dict]:
        variants = self._inner._build_query_variants(query) or [query]
        fallback_results: List[Dict] = []
        http_worked = False
        for variant in variants:
            api_results = await asyncio.to_thread(
                self._inner._fetch_search_api_http_sync,
                variant,
            )
            if api_results is None:
                http_worked = False
                break
            http_worked = True
            if not fallback_results and api_results:
                fallback_results = api_results
            if self._inner._has_brand_hit(variant, api_results):
                return api_results
        return fallback_results if http_worked else []


class VendorHttpSearchEngine:
    """Fast pure-HTTP search engine (PharmEasy, PlatinumRx, Truemeds, 1mg API)."""

    def __init__(self, delay: float = 0.5, timeout_s: float = 20.0):
        from scrapers.pharmeasy import PharmEasyScraper
        from scrapers.platinumrx import PlatinumRxScraper
        from scrapers.truemeds import TruemedsScraper

        self.timeout_s = timeout_s
        self.scrapers = [
            PharmEasyScraper(delay=delay),
            PlatinumRxScraper(delay=delay),
            TruemedsScraper(delay=delay),
            _OneMgHttpScraper(delay=delay),
        ]
        self._platform_stats: Dict[str, Dict[str, int]] = {}

    async def _search_one(self, scraper: Any, query: str) -> List[Dict]:
        name = scraper.platform_name
        had_error = False
        try:
            results = await asyncio.wait_for(
                scraper.search_async(query),
                timeout=self.timeout_s,
            )
        except Exception as exc:
            had_error = True
            logger.warning(f"[{name}] HTTP search failed for {query!r}: {exc}")
            results = []
        stat = self._platform_stats.setdefault(
            name, {"searched": 0, "found": 0, "errors": 0}
        )
        stat["searched"] += 1
        stat["found"] += len(results)
        if had_error:
            stat["errors"] += 1
        return results

    async def search_all_async(self, query: str) -> List[Dict]:
        return await self.search_selected_async(query, self.scrapers)

    async def search_selected_async(self, query: str, scrapers: List[Any]) -> List[Dict]:
        if not scrapers:
            return []
        batches = await asyncio.gather(
            *(self._search_one(s, query) for s in scrapers),
            return_exceptions=True,
        )
        merged: List[Dict] = []
        for batch in batches:
            if isinstance(batch, list):
                merged.extend(batch)
        return merged

    async def search_1mg_async(self, query: str) -> List[Dict]:
        """Pure-HTTP 1mg lookup used by ScrapeAndSync._lookup_1mg_salt during validation."""
        for scraper in self.scrapers:
            if getattr(scraper, "platform_name", "").lower() == "1mg":
                return await self._search_one(scraper, query)
        return []

    def close(self) -> None:
        """Synchronously close wrapped HTTP scrapers (called by ScrapeAndSync.close)."""
        for scraper in self.scrapers:
            close_fn = getattr(scraper, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def dead_platforms(self, min_queries: int = 5) -> set:
        dead = set()
        for name, stat in self._platform_stats.items():
            if stat["found"] == 0 and (stat["searched"] >= min_queries or stat["errors"] >= 3):
                dead.add(name.lower())
        return dead

    def drift_alarm(self, min_queries: int = 20, soft_rate: float = 0.10):
        return []

    async def shutdown_async(self):
        self.close()


def _build_syncer(db_handle: Any, client: Any, http_only: bool):
    """Instantiate ScrapeAndSync bound to an existing DB handle without Chromium in HTTP mode."""
    from detail_scraper import ClinicalDetailScraper
    from scrapers.pdp_fetch import PdpFetcher
    from sync_and_scrape import ScrapeAndSync

    if not http_only:
        syncer = ScrapeAndSync()
        return syncer

    syncer = object.__new__(ScrapeAndSync)
    syncer.client = client
    syncer.db = db_handle
    syncer.medicines_col = db_handle.get_collection("medicines")
    syncer.prices_col = db_handle.get_collection("prices")
    syncer.history_col = db_handle.get_collection("price_history")
    syncer.engine = VendorHttpSearchEngine(delay=0.5)
    syncer.clinical_fetcher = ClinicalDetailScraper(delay=0.5)
    syncer.pdp_fetcher = PdpFetcher(delay=0.5)
    syncer.last_drift_alarms = []
    return syncer


def _pending_claim_query(now: datetime, max_attempts: int = MAX_QUEUE_ATTEMPTS) -> Dict[str, Any]:
    return {
        "$and": [
            {"$or": [
                {"status": "PENDING"},
                {"status": "PROCESSING", "claimed_at": {"$lte": now - timedelta(minutes=CLAIM_LEASE_MINUTES)}},
                {"status": "PROCESSING", "claimed_at": {"$exists": False}},
            ]},
            {
                "$or": [
                    {"attempts": {"$lt": max_attempts}},
                    {"attempts": {"$exists": False}},
                ]
            },
            {
                "$or": [
                    {"next_attempt_at": {"$lte": now}},
                    {"next_attempt_at": {"$exists": False}},
                    {"next_attempt_at": None},
                ]
            },
        ],
    }


def claim_next_vendor_salt_item(
    queue_col: Any,
    now: Optional[datetime] = None,
    max_attempts: int = MAX_QUEUE_ATTEMPTS,
) -> Optional[Dict[str, Any]]:
    """Claim new requests first, then rotate retries by oldest attempt."""
    ts = now or datetime.utcnow()
    return queue_col.find_one_and_update(
        _pending_claim_query(ts, max_attempts=max_attempts),
        {
            "$set": {
                "status": "PROCESSING",
                "claimed_at": ts,
                "last_attempt_at": ts,
                "claim_token": uuid.uuid4().hex,
                "updated_at": ts,
            },
            "$inc": {"attempts": 1},
        },
        sort=CLAIM_ORDER,
        return_document=ReturnDocument.AFTER,
    )


def find_resolved_medicine(
    medicines_col: Any,
    raw_query: str,
    original_name: str = "",
    claimed_at: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Locate the persisted MEDSAVE.medicines document matching the scraped query."""
    def fresh(doc):
        if not doc or claimed_at is None:
            return bool(doc)
        checked_at = doc.get("salt_evidence_checked_at")
        return bool(checked_at and checked_at.replace(tzinfo=None) >= claimed_at.replace(tzinfo=None)
                    and doc.get("salt_verified") is True and len(set(doc.get("salt_evidence_sources") or [])) >= 2
                    and str(doc.get("salt_evidence_salt") or "").strip().casefold() == str(doc.get("salt") or "").strip().casefold())

    candidates_to_check = [q.strip() for q in (raw_query, original_name) if q and q.strip()]
    for name in candidates_to_check:
        norm = name.lower()
        doc = medicines_col.find_one({"normalized_name": norm})
        if fresh(doc):
            return doc

    for name in candidates_to_check:
        ident = parse_identity(name)
        prefix = brand_prefix(name)
        if not prefix:
            continue
        cursor = medicines_col.find(
            {"normalized_name": {"$regex": f"^{re.escape(prefix)}", "$options": "i"}}
        )
        for cand in cursor:
            cand_ident = parse_identity(
                cand.get("normalized_name") or cand.get("name") or "",
                cand.get("salt", ""),
            )
            if fresh(cand) and is_same_medicine(ident, cand_ident):
                return cand
    return None


def _mark_retry_or_terminal(
    queue_col: Any,
    item: Dict[str, Any],
    *,
    terminal_status: str,
    error_message: str,
    now: datetime,
    max_attempts: int = MAX_QUEUE_ATTEMPTS,
) -> str:
    attempts = int(item.get("attempts") or 1)
    if attempts >= max_attempts:
        status = terminal_status
        next_attempt_at = None
    else:
        status = "PENDING"
        backoff_minutes = 15 * (2 ** (attempts - 1))
        next_attempt_at = now + timedelta(minutes=backoff_minutes)

    res = queue_col.update_one(
        {
            "_id": item["_id"],
            "status": "PROCESSING",
            "claim_token": item.get("claim_token"),
            "pending_salt_rescrape": {"$ne": True},
        },
        {
            "$set": {
                "status": status,
                "attempts": attempts,
                "next_attempt_at": next_attempt_at,
                "updated_at": now,
                "last_error": error_message[:300],
                "last_attempt_finished_at": now,
                "last_attempt_outcome": terminal_status,
                "last_attempt_error": error_message[:300],
            }
        },
    )
    if res is not None and getattr(res, "matched_count", 1) == 0:
        requeue = queue_col.update_one(
            {
                "_id": item["_id"],
                "status": "PROCESSING",
                "claim_token": item.get("claim_token"),
                "pending_salt_rescrape": True,
            },
            {
                "$set": {
                    "status": "PENDING",
                    "attempts": 0,
                    "lookup_reason": "salt",
                    "next_attempt_at": now,
                    "updated_at": now,
                    "last_error": None,
                    "last_attempt_finished_at": now,
                    "last_attempt_outcome": terminal_status,
                    "last_attempt_error": error_message[:300],
                },
                "$unset": {
                    "claim_token": "",
                    "claimed_at": "",
                    "pending_salt_rescrape": "",
                    "pending_salt_invoice_ref": "",
                    "resolution_kind": "",
                },
            },
        )
        if requeue is not None and getattr(requeue, "matched_count", 0) == 1:
            return "PENDING"
    return status


async def process_vendor_salt_queue_async(
    db_handle: Any,
    syncer: Any,
    *,
    limit: int = DEFAULT_LIMIT,
    dry_run: bool = False,
    max_attempts: int = MAX_QUEUE_ATTEMPTS,
    max_runtime_seconds: float = 25 * 60,
) -> Dict[str, Any]:
    """Claim and resolve up to `limit` items from MEDSAVE.vendor_salt_queue."""
    queue_col = db_handle.get_collection("vendor_salt_queue")
    if not dry_run:
        # Fail closed if uniqueness cannot be enforced.
        queue_col.create_index("identity_key", unique=True)
        if hasattr(queue_col, "update_many"):
            queue_col.update_many(
                {"status": "PROCESSING", "claimed_at": {"$lte": datetime.utcnow() - timedelta(minutes=CLAIM_LEASE_MINUTES)},
                 "attempts": {"$gte": max_attempts}},
                {"$set": {
                    "status": "FAILED", "last_error": "Worker lease expired after final attempt.",
                    "last_attempt_outcome": "FAILED", "last_attempt_finished_at": datetime.utcnow(),
                    "last_attempt_error": "Worker lease expired after final attempt.",
                    "updated_at": datetime.utcnow(),
                }},
            )
    medicines_col = db_handle.get_collection("medicines")
    stats: Dict[str, Any] = {
        "claimed": 0,
        "resolved": 0,
        "retried": 0,
        "not_found": 0,
        "failed": 0,
        "dry_run_candidates": 0,
    }

    if dry_run:
        now = datetime.utcnow()
        candidates = list(
            queue_col.find(_pending_claim_query(now, max_attempts=max_attempts))
            .sort(CLAIM_ORDER)
            .limit(max(1, limit))
        )
        stats["dry_run_candidates"] = len(candidates)
        for doc in candidates:
            logger.info(
                f"[DRY-RUN] Would resolve identity_key={doc.get('identity_key')!r} "
                f"raw_query={doc.get('raw_query')!r} hits={doc.get('hit_count', 1)}"
            )
        return stats

    deadline = time.monotonic() + max(0, max_runtime_seconds)
    try:
        for _ in range(max(0, limit)):
            if time.monotonic() >= deadline:
                break
            now = datetime.utcnow()
            item = claim_next_vendor_salt_item(
                queue_col,
                now=now,
                max_attempts=max_attempts,
            )
            if not item:
                break

            stats["claimed"] += 1
            raw_query = (item.get("raw_query") or item.get("original_name") or "").strip()
            original_name = (item.get("original_name") or raw_query).strip()
            if not raw_query:
                final_status = _mark_retry_or_terminal(
                    queue_col,
                    item,
                    terminal_status="FAILED",
                    error_message="Missing raw_query on vendor_salt_queue entry.",
                    now=datetime.utcnow(),
                    max_attempts=max_attempts,
                )
                if final_status == "FAILED":
                    stats["failed"] += 1
                else:
                    stats["retried"] += 1
                continue

            try:
                syncer._last_vendor_pack_only = None
                syncer._last_vendor_error = None
                syncer._last_vendor_resolved_query = None
                process_kwargs: Dict[str, Any] = {
                    "existing_med_id": None,
                    "force_clinical": True,
                    "allow_substitute_discovery": False,
                    "verify_dropped_substitutes": False,
                    "expand_substitutes": False,
                    "require_vendor_consensus": True,
                }
                from sync_and_scrape import _vendor_pack, _vendor_topical_pack
                topical_pack = _vendor_topical_pack(original_name)
                process_kwargs["vendor_invoice_name"] = original_name
                if item.get("packing"):
                    process_kwargs["vendor_invoice_pack"] = item["packing"]
                if item.get("vendor_reference_url"):
                    process_kwargs["vendor_reference_url"] = item["vendor_reference_url"]
                if item.get("lookup_reason") == "pack_size" and not item.get("pending_salt_rescrape"):
                    process_kwargs["allow_pack_only"] = True
                scraped_ok = await asyncio.wait_for(
                    syncer._process_medicine(raw_query, **process_kwargs),
                    timeout=min(ITEM_TIMEOUT_SECONDS, max(1, deadline - time.monotonic())),
                )
                resolved_query = getattr(syncer, "_last_vendor_resolved_query", None) or raw_query
                med = find_resolved_medicine(medicines_col, resolved_query, original_name, item.get("claimed_at"))
                resolved_salt = (med or {}).get("salt", "").strip()
                pack_only = getattr(syncer, "_last_vendor_pack_only", None)
                if scraped_ok and med and is_valid_resolved_salt(resolved_salt):
                    done_now = datetime.utcnow()
                    resolved_pack = item.get("pack_size") or med.get("pack_size", "") or ""
                    if topical_pack and not item.get("pack_size"):
                        grams = float(topical_pack["grams"])
                        if _vendor_pack({"pack_size": resolved_pack}) == (grams, "weight"):
                            resolved_pack = f"{grams:g} g"
                    queue_col.update_one(
                        {"_id": item["_id"], "status": "PROCESSING", "claim_token": item.get("claim_token")},
                        {
                            "$set": {
                                "status": "RESOLVED",
                                "medsave_id": str(med["_id"]),
                                "resolved_salt": resolved_salt,
                                "salt_evidence_sources": med.get("salt_evidence_sources", []),
                                "dosage_form": med.get("dosage_form", "") or "",
                                "pack_size": resolved_pack,
                                "prescription_status": med.get("prescription_status", "") or "",
                                "manufacturer": (
                                    med.get("manufacturer", "")
                                    or item.get("manufacturer")
                                    or ""
                                ),
                                "resolved_at": done_now,
                                "updated_at": done_now,
                                "last_error": None,
                                "last_attempt_finished_at": done_now,
                                "last_attempt_outcome": "RESOLVED",
                                "last_attempt_error": None,
                            },
                            "$unset": {
                                "pending_salt_rescrape": "",
                                "pending_salt_invoice_ref": "",
                            },
                        },
                    )
                    stats["resolved"] += 1
                elif (
                    scraped_ok
                    and item.get("lookup_reason") == "pack_size"
                    and isinstance(pack_only, dict)
                    and str(pack_only.get("pack_size") or "").strip()
                ):
                    done_now = datetime.utcnow()
                    pack_size_val = str(pack_only["pack_size"]).strip()
                    pack_form_val = str(pack_only.get("dosage_form") or "")
                    done_res = queue_col.update_one(
                        {
                            "_id": item["_id"],
                            "status": "PROCESSING",
                            "claim_token": item.get("claim_token"),
                            "pending_salt_rescrape": {"$ne": True},
                        },
                        {
                            "$set": {
                                "status": "RESOLVED",
                                "resolution_kind": "pack_only",
                                "resolved_salt": "",
                                "pack_size": pack_size_val,
                                "dosage_form": pack_form_val,
                                "resolved_at": done_now,
                                "updated_at": done_now,
                                "last_error": None,
                                "last_attempt_finished_at": done_now,
                                "last_attempt_outcome": "PACK_ONLY",
                                "last_attempt_error": None,
                            }
                        },
                    )
                    if done_res is not None and getattr(done_res, "matched_count", 1) == 0:
                        requeue_res = queue_col.update_one(
                            {
                                "_id": item["_id"],
                                "status": "PROCESSING",
                                "claim_token": item.get("claim_token"),
                                "pending_salt_rescrape": True,
                            },
                            {
                                "$set": {
                                    "status": "PENDING",
                                    "attempts": 0,
                                    "lookup_reason": "salt",
                                    "pack_size": pack_size_val,
                                    "dosage_form": pack_form_val,
                                    "next_attempt_at": done_now,
                                    "updated_at": done_now,
                                    "last_error": None,
                                    "last_attempt_finished_at": done_now,
                                    "last_attempt_outcome": "PACK_ONLY",
                                    "last_attempt_error": None,
                                },
                                "$unset": {
                                    "claim_token": "",
                                    "claimed_at": "",
                                    "pending_salt_rescrape": "",
                                    "pending_salt_invoice_ref": "",
                                    "resolution_kind": "",
                                },
                            },
                        )
                        if requeue_res is not None and getattr(requeue_res, "matched_count", 0) == 1:
                            stats["retried"] += 1
                    else:
                        stats["resolved"] += 1
                else:
                    reason = getattr(syncer, "_last_vendor_error", None) or (
                        "Scraped medicine lacked valid molecular salt."
                        if med
                        else "No matching pharmacy listing or salt found."
                    )
                    final_status = _mark_retry_or_terminal(
                        queue_col,
                        item,
                        terminal_status="NOT_FOUND",
                        error_message=reason,
                        now=datetime.utcnow(),
                        max_attempts=max_attempts,
                    )
                    if final_status == "NOT_FOUND":
                        stats["not_found"] += 1
                    else:
                        stats["retried"] += 1
            except Exception as exc:
                logger.exception(f"Error processing vendor_salt_queue item {raw_query!r}: {exc}")
                final_status = _mark_retry_or_terminal(
                    queue_col,
                    item,
                    terminal_status="FAILED",
                    error_message=str(exc),
                    now=datetime.utcnow(),
                    max_attempts=max_attempts,
                )
                if final_status == "FAILED":
                    stats["failed"] += 1
                else:
                    stats["retried"] += 1
    finally:
        engine = getattr(syncer, "engine", None)
        shutdown_fn = getattr(engine, "shutdown_async", None)
        if callable(shutdown_fn):
            try:
                await shutdown_fn()
            except Exception as exc:
                logger.warning(f"Search engine shutdown warning: {exc}")

    return stats


def requeue_vendor_salt_item(queue_col, identity_key: str) -> bool:
    """Explicitly retry a terminal item; never interrupt an active claim."""
    result = queue_col.update_one(
        {"identity_key": identity_key, "status": {"$in": ["FAILED", "NOT_FOUND", "RESOLVED"]}},
        {"$set": {"status": "PENDING", "attempts": 0, "next_attempt_at": datetime.utcnow(),
                  "updated_at": datetime.utcnow(), "last_error": None},
         "$unset": {"claim_token": "", "claimed_at": "", "resolved_at": "", "vendor_published_at": "", "vendor_publish_status": "", "vendor_publish_claimed_at": "", "vendor_publish_claim_token": ""}},
    )
    return bool(result.modified_count)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Resolve MEDSAVE.vendor_salt_queue entries using real pharmacy scrapers."
    )
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="Max queue items per run.")
    parser.add_argument(
        "--http-only",
        action="store_true",
        help="Use pure-HTTP pharmacy scrapers only (skip Playwright browser startup).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List eligible pending queue entries without mutating DB.",
    )
    parser.add_argument("--retry-identity", help="Explicitly retry a specific terminal queue identity, without scraping.")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )

    load_dotenv()
    mongo_url = (os.getenv("MONGO_URL") or "").strip()
    if not mongo_url:
        logger.error(
            "MONGO_URL is not set in environment/.env. Refusing to run without database URI."
        )
        return 1

    db_name = (os.getenv("MONGO_DB_NAME") or "MEDSAVE").strip() or "MEDSAVE"
    client = MongoClient(mongo_url)
    try:
        db_handle = client.get_database(db_name)
        if args.retry_identity:
            if args.dry_run:
                parser.error("--retry-identity and --dry-run cannot be combined")
            return 0 if requeue_vendor_salt_item(db_handle.get_collection("vendor_salt_queue"), args.retry_identity.strip()) else 1
        syncer = None if args.dry_run else _build_syncer(db_handle, client, http_only=args.http_only)
        stats = asyncio.run(
            process_vendor_salt_queue_async(
                db_handle,
                syncer,
                limit=args.limit,
                dry_run=args.dry_run,
            )
        )
        logger.info(f"vendor_salt_worker finished: {stats}")
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
