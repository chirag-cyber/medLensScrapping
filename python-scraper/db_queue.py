"""
MedLens Scraper — Database-Backed Task Queue
=============================================
Stateless task queue for GitHub Actions workers with atomic claim semantics.
Enforces:
- Hard Rule 2: Multi-document transactions required in production.
- Hard Rule 3: Price observation monotonicity (stale/out-of-order writes rejected).
- Atomic claim ownership with heartbeat-based stale recovery.
"""

import logging
from datetime import datetime, timedelta
from bson import ObjectId
from pymongo import ReturnDocument, WriteConcern
from pymongo.errors import BulkWriteError, OperationFailure

logger = logging.getLogger(__name__)

MAX_DISCOVERY_ATTEMPTS = 5


def is_valid_discovery_query(raw_query: str) -> bool:
    """Reject empty, short, non-alphabetic, or excessively long garbage queries."""
    q = (raw_query or "").strip()
    if len(q) < 3 or len(q) > 80:
        return False
    if len(q.split()) > 6:
        return False
    alpha_count = sum(1 for ch in q if ch.isascii() and ch.isalpha())
    return alpha_count >= 3


def mark_discovery_failure(
    db,
    miss_id,
    error_reason: str,
    *,
    max_attempts: int = MAX_DISCOVERY_ATTEMPTS,
    terminal_status: str = "EXHAUSTED",
) -> str:
    """Record a failed discovery attempt, exhausting the miss after max_attempts."""
    now = datetime.utcnow()
    doc = db.search_misses.find_one({"_id": miss_id}, {"discovery_attempts": 1})
    attempts = int((doc or {}).get("discovery_attempts") or 0) + 1
    if attempts >= max_attempts:
        new_status = terminal_status
        updates = {
            "status": new_status,
            "last_discovery_attempt_at": now,
            "last_discovery_error": str(error_reason)[:500],
        }
        db.search_misses.update_one(
            {"_id": miss_id},
            {
                "$set": updates,
                "$unset": {"next_discovery_at": ""},
                "$inc": {"discovery_attempts": 1},
            },
        )
        return new_status

    db.search_misses.update_one(
        {"_id": miss_id},
        {
            "$set": {
                "status": "PENDING_DISCOVERY",
                "last_discovery_attempt_at": now,
                "next_discovery_at": now + timedelta(hours=24),
                "last_discovery_error": str(error_reason)[:500],
            },
            "$inc": {"discovery_attempts": 1},
        },
    )
    return "PENDING_DISCOVERY"


def medicine_exists_by_identity(db, raw_query: str, expected_salt: str = "") -> bool:
    """Return True if a medicine matching raw_query + expected_salt already exists in db.medicines."""
    import re
    from medicine_identity import parse_identity, is_same_medicine, brand_prefix

    norm_name = (raw_query or "").strip().lower()
    if not norm_name:
        return True
    medicines_col = getattr(db, "medicines", None)
    if medicines_col is None:
        return False
    if medicines_col.find_one({"normalized_name": norm_name}, {"_id": 1}):
        return True
    cand_ident = parse_identity(norm_name, expected_salt or "")
    prefix = brand_prefix(norm_name)
    if not prefix:
        return False
    anchored = f"^{re.escape(prefix)}"
    for existing in medicines_col.find(
        {"normalized_name": {"$regex": anchored, "$options": "i"}},
        {"normalized_name": 1, "name": 1, "salt": 1},
    ):
        existing_ident = parse_identity(
            existing.get("normalized_name") or existing.get("name") or "",
            existing.get("salt", ""),
        )
        if is_same_medicine(cand_ident, existing_ident):
            return True
    return False


def enqueue_discovery_candidates(
    db,
    candidates,
    *,
    source: str = "substitute_discovery",
    parent_med_id=None,
    expected_salt: str = "",
    max_enqueue: int = 10,
) -> list:
    """Queue verified same-salt missing medicines into db.search_misses for discovery."""
    if db is None or not candidates:
        return []
    misses_col = getattr(db, "search_misses", None)
    if misses_col is None:
        return []

    now = datetime.utcnow()
    seen_norm = set()
    queued = []
    for raw in candidates:
        if len(queued) >= max_enqueue:
            break
        raw_query = " ".join(str(raw or "").split()).strip()
        norm_query = raw_query.lower()
        if not raw_query or norm_query in seen_norm:
            continue
        if not is_valid_discovery_query(raw_query):
            continue
        seen_norm.add(norm_query)
        if medicine_exists_by_identity(db, raw_query, expected_salt=expected_salt):
            continue

        set_on_insert = {
            "raw_query": raw_query,
            "intent": "QUALIFIED_MEDICINE",
            "status": "PENDING_DISCOVERY",
            "discovery_source": source,
            "first_seen_at": now,
        }
        if parent_med_id is not None:
            set_on_insert["parent_medicine_id"] = parent_med_id
        if expected_salt:
            set_on_insert["expected_salt"] = expected_salt

        res = misses_col.update_one(
            {"normalized_query": norm_query},
            {
                "$inc": {"hit_count": 1},
                "$setOnInsert": set_on_insert,
                "$set": {"last_seen_at": now},
            },
            upsert=True,
        )
        if getattr(res, "upserted_id", None) is not None:
            queued.append(raw_query)

    return queued


def is_storage_quota_error(error: Exception) -> bool:
    """Atlas uses code 8000 for multiple errors; only classify storage failures."""
    return isinstance(error, OperationFailure) and any(
        phrase in str(error).lower()
        for phrase in ("space quota", "storage quota", "writes are blocked")
    )


def _eligible_states(now, refresh_hours):
    return {"$or": [
        {"sync_status": "READY", "$or": [
            {"next_sync_attempt_at": None},
            {"next_sync_attempt_at": {"$lte": now}},
        ]},
        {"sync_status": "SUCCESS", "last_synced_at": {"$lte": now - timedelta(hours=refresh_hours)}},
    ]}


def compute_hot_priority_score(demand_7d: int, demand_prior_7d: int, staleness_hours: float) -> float:
    """
    Demand-driven hot priority formula with smoothing and volume floors.
    - Floor: demand_7d < 10 -> trend_multiplier = 1.0
    - Laplace smoothing: (demand_7d + 10) / (demand_prior_7d + 10)
    - Cap: min(max(raw_trend, 0.5), 2.5)
    - Score = (demand_7d * trend_multiplier) + (0.5 * staleness_hours)
    """
    if demand_7d < 10:
        trend_multiplier = 1.0
    else:
        raw_trend = (demand_7d + 10.0) / (demand_prior_7d + 10.0)
        trend_multiplier = max(0.5, min(2.5, raw_trend))
        
    return float((demand_7d * trend_multiplier) + (0.5 * staleness_hours))


def _deterministic_shard_id(med_id, total_shards: int) -> int:
    """Deterministically map a medicine _id into 0..total_shards-1."""
    raw = str(med_id)
    try:
        return int(raw[-4:], 16) % total_shards
    except ValueError:
        return sum(ord(ch) for ch in raw) % total_shards


def _rebalance_shards_if_needed(db, total_shards: int) -> int:
    """Idempotently spread existing sync_state docs across 0..total_shards-1 when expanded.

    Safe under concurrent matrix startup:
    - Does not shrink shards when a higher shard count is already active (e.g. hot-sync default=4).
    - Preserves active IN_PROGRESS / lock_until claims and never resets next_due_at or last_synced_at.
    """
    if total_shards <= 1:
        return 0

    existing_count = db.medicine_sync_state.count_documents({})
    if existing_count < total_shards:
        return 0

    # If a higher shard index already exists (e.g. 8-shard catalog roll is active while
    # hot-sync calls with default total_shards=4), never down-rebalance.
    if db.medicine_sync_state.find_one({"shard_id": {"$gte": total_shards}}, {"_id": 1}) is not None:
        return 0

    has_upper_half = db.medicine_sync_state.find_one(
        {"shard_id": {"$gte": total_shards // 2}}, {"_id": 1}
    ) is not None
    missing_top_shard = (
        existing_count >= total_shards * 2
        and db.medicine_sync_state.find_one({"shard_id": total_shards - 1}, {"_id": 1}) is None
    )
    if has_upper_half and not missing_top_shard:
        return 0

    now = datetime.utcnow()
    ids_by_shard: dict[int, list] = {}
    for doc in db.medicine_sync_state.find({}, {"_id": 1, "shard_id": 1}):
        med_id = doc["_id"]
        target_shard = _deterministic_shard_id(med_id, total_shards)
        if doc.get("shard_id") != target_shard:
            ids_by_shard.setdefault(target_shard, []).append(med_id)

    updated = 0
    col = db.medicine_sync_state.with_options(write_concern=WriteConcern(w="majority"))
    for target_shard, shard_ids in ids_by_shard.items():
        for start in range(0, len(shard_ids), 5000):
            chunk = shard_ids[start:start + 5000]
            res = col.update_many(
                {
                    "_id": {"$in": chunk},
                    "shard_id": {"$ne": target_shard},
                    "sync_status": {"$ne": "IN_PROGRESS"},
                    "$or": [
                        {"lock_until": {"$exists": False}},
                        {"lock_until": None},
                        {"lock_until": {"$lte": now}},
                    ],
                },
                {"$set": {"shard_id": target_shard}},
            )
            updated += res.modified_count

    if updated:
        logger.info("Rebalanced %d medicine_sync_state records across %d shards.", updated, total_shards)
    return updated


def initialize_sync_states_if_needed(db, total_shards: int = 4):
    """
    Ensures every medicine document in `medicines` has a corresponding
    `medicine_sync_state` record. Shard IDs are deterministically distributed.
    Uses memory-efficient streaming to avoid large Mongo $nin query limits.
    """
    logger.info("Verifying operational sync state synchronization...")
    highest = db.medicine_sync_state.find_one({}, {"shard_id": 1}, sort=[("shard_id", -1)])
    effective_shards = max(total_shards, int(highest["shard_id"]) + 1) if highest and isinstance(highest.get("shard_id"), int) else total_shards

    existing_count = db.medicine_sync_state.count_documents({})
    total_meds = db.medicines.count_documents({})
    if existing_count >= total_meds and total_meds > 0:
        _rebalance_shards_if_needed(db, total_shards)
        logger.info("Operational sync state fully initialized (%d / %d records).", existing_count, total_meds)
        return

    logger.info("Fetching existing sync state IDs (%d existing)...", existing_count)
    existing_state_ids = {doc["_id"] for doc in db.medicine_sync_state.find({}, {"_id": 1})}
    
    inserts = []
    total_inserted = 0

    def _flush_inserts(batch):
        nonlocal total_inserted
        if not batch:
            return
        try:
            db.medicine_sync_state.insert_many(batch, ordered=False)
            total_inserted += len(batch)
        except BulkWriteError as bwe:
            non_dup = [err for err in bwe.details.get("writeErrors", []) if err.get("code") != 11000]
            if non_dup:
                raise
            total_inserted += int(bwe.details.get("nInserted") or 0)

    cursor = db.medicines.find({}, {"_id": 1})
    for doc in cursor:
        med_id = doc["_id"]
        if med_id in existing_state_ids:
            continue

        # Deterministic shard assignment based on ObjectId hash
        shard_id = _deterministic_shard_id(med_id, effective_shards)
        inserts.append({
            "_id": med_id,
            "shard_id": shard_id,
            "sync_status": "READY",
            "sync_tier": "warm",
            "sync_run_id": None,
            "sync_started_at": None,
            "heartbeat_at": None,
            "last_synced_at": None,
            "last_sync_duration_ms": 0,
            "sync_failure_count": 0,
            "last_failure_reason": None,
            "platform_coverage": 0,
            "version": 1
        })
        if len(inserts) >= 1000:
            _flush_inserts(inserts)
            existing_state_ids.update(d["_id"] for d in inserts)
            logger.info("Initialized %d / %d medicine_sync_state records...", total_inserted, total_meds - existing_count)
            inserts = []
            
    if inserts:
        _flush_inserts(inserts)
        logger.info("Sync state initialization complete: inserted %d records.", total_inserted)

    _rebalance_shards_if_needed(db, total_shards)


SYNC_RETRY_DELAY = timedelta(hours=1)
SYNC_MAX_FAILURES = 5


def recover_stale_in_progress(db, stale_timeout_sec: int = 1200):
    """Sweeps expired IN_PROGRESS tasks whose runner crashed or timed out."""
    now = datetime.utcnow()
    stale_cutoff = now - timedelta(seconds=stale_timeout_sec)
    
    states = db.medicine_sync_state.with_options(write_concern=WriteConcern(w="majority"))
    stale = {"sync_status": "IN_PROGRESS", "heartbeat_at": {"$lt": stale_cutoff}}
    recovered = 0
    for status, failure_filter in (
        ("FAILED", {"sync_failure_count": {"$gte": SYNC_MAX_FAILURES - 1}}),
        ("READY", {"$or": [
            {"sync_failure_count": {"$lt": SYNC_MAX_FAILURES - 1}},
            {"sync_failure_count": None},
        ]}),
    ):
        result = states.update_many(
            {**stale, **failure_filter},
            {
                "$set": {
                    "sync_status": status,
                    "sync_run_id": None,
                    "last_failure_reason": "HEARTBEAT_TIMEOUT_RECOVERED",
                    "last_sync_attempt_at": now,
                    "next_sync_attempt_at": now + SYNC_RETRY_DELAY if status == "READY" else None,
                },
                "$inc": {"sync_failure_count": 1, "version": 1},
            },
        )
        recovered += result.modified_count
    if recovered:
        logger.warning("Recovered %d stale runner claims.", recovered)


def claim_batch_atomic(db, shard_id: int, run_id: str, batch_size: int = 10, stale_timeout_sec: int = 1200,
                       exclude_ids=None, *, recover_stale=True) -> list:
    """
    Atomically claims READY or day-old successful medicines for shard_id.
    """
    if recover_stale:
        recover_stale_in_progress(db, stale_timeout_sec)
    now = datetime.utcnow()
    claimed_ids = []
    
    for _ in range(batch_size):
        doc = db.medicine_sync_state.with_options(write_concern=WriteConcern(w="majority")).find_one_and_update(
            {
                "shard_id": shard_id,
                "_id": {"$nin": list(exclude_ids or [])},
                **_eligible_states(now, refresh_hours=24),
            },
            {
                "$set": {
                    "sync_status": "IN_PROGRESS",
                    "sync_run_id": run_id,
                    "sync_started_at": now,
                    "heartbeat_at": now
                },
                "$inc": {"version": 1}
            },
            sort=[("next_sync_attempt_at", 1), ("last_synced_at", 1), ("_id", 1)],
            return_document=ReturnDocument.AFTER
        )
        if not doc:
            break
        claimed_ids.append(doc["_id"])
    return claimed_ids


def claim_hot_batch_atomic(db, run_id: str, batch_size: int = 250, stale_timeout_sec: int = 1200,
                           exclude_ids=None, *, recover_stale=True) -> list:
    """
    Selects and claims top priority hot medicines derived from 7-day demand and staleness.
    """
    if recover_stale:
        recover_stale_in_progress(db, stale_timeout_sec)
    now = datetime.utcnow()
    seven_days_ago = (now - timedelta(days=7)).strftime("%Y-%m-%d")
    fourteen_days_ago = (now - timedelta(days=14)).strftime("%Y-%m-%d")

    # Aggregate 7d and prior 7d demand per medicine
    pipeline = [
        {"$match": {"date": {"$gte": fourteen_days_ago}}},
        {
            "$group": {
                "_id": "$medicine_id",
                "demand_7d": {
                    "$sum": {
                        "$cond": [{"$gte": ["$date", seven_days_ago]}, "$search_hits", 0]
                    }
                },
                "demand_prior_7d": {
                    "$sum": {
                        "$cond": [{"$lt": ["$date", seven_days_ago]}, "$search_hits", 0]
                    }
                }
            }
        },
        {"$match": {"demand_7d": {"$gt": 0}}},
        {"$sort": {"demand_7d": -1}},
        {"$limit": 500}
    ]
    
    hot_demand = list(db.demand_daily_buckets.aggregate(pipeline))
    excluded = set(exclude_ids or [])
    excluded_strs = {str(x) for x in excluded}

    lookup_ids = []
    seen_lookup = set()
    for item in hot_demand:
        raw_id = item["_id"]
        if raw_id in excluded or str(raw_id) in excluded_strs:
            continue
        if isinstance(raw_id, ObjectId):
            candidates = (raw_id, str(raw_id))
        else:
            raw_str = str(raw_id)
            candidates = (ObjectId(raw_str), raw_str) if ObjectId.is_valid(raw_str) else (raw_str,)
        for cand in candidates:
            if cand not in seen_lookup:
                seen_lookup.add(cand)
                lookup_ids.append(cand)

    # One read for the whole candidate set, rather than up to 500 round trips
    # every time the lazy runner claims its next medicine.
    states = {doc["_id"]: doc for doc in db.medicine_sync_state.find({
        "_id": {"$in": lookup_ids}, **_eligible_states(now, refresh_hours=4),
    })} if lookup_ids else {}
    states_by_str = {str(k): v for k, v in states.items()}
    candidate_scores = []
    seen_state_ids = set()

    for item in hot_demand:
        raw_id = item["_id"]
        if raw_id in excluded or str(raw_id) in excluded_strs:
            continue
        state = states.get(raw_id) or states_by_str.get(str(raw_id))
        if not state:
            continue
        med_id = state["_id"]
        if med_id in seen_state_ids or med_id in excluded or str(med_id) in excluded_strs:
            continue
        seen_state_ids.add(med_id)
        d7 = item.get("demand_7d", 0)
        dp = item.get("demand_prior_7d", 0)
        last_sync = state.get("last_synced_at")
        staleness_h = (now - last_sync).total_seconds() / 3600.0 if last_sync else 168.0
        score = compute_hot_priority_score(d7, dp, staleness_h)
        candidate_scores.append((bool(state.get("sync_failure_count")), -score, med_id))

    candidate_scores.sort(key=lambda candidate: candidate[:2])
    claimed = []
    for _, _, med_id in candidate_scores:
        if len(claimed) >= batch_size:
            break
        doc = db.medicine_sync_state.with_options(write_concern=WriteConcern(w="majority")).find_one_and_update(
            {"_id": med_id, **_eligible_states(now, refresh_hours=4)},
            {
                "$set": {
                    "sync_status": "IN_PROGRESS",
                    "sync_run_id": run_id,
                    "sync_started_at": now,
                    "heartbeat_at": now,
                    "sync_tier": "hot"
                },
                "$inc": {"version": 1}
            },
            return_document=ReturnDocument.AFTER
        )
        if doc:
            claimed.append(doc["_id"])
    return claimed


def update_heartbeat(db, med_id, run_id: str):
    """Keep-alive heartbeat for long-running sync operations."""
    db.medicine_sync_state.update_one(
        {"_id": med_id, "sync_run_id": run_id, "sync_status": "IN_PROGRESS"},
        {"$set": {"heartbeat_at": datetime.utcnow()}}
    )


def finalize_sync_atomic(
    client,
    db,
    med_id,
    run_id: str,
    price_entries: list,
    history_rows: list,
    duration_ms: int,
    dead_platforms=None,
) -> tuple[bool, str]:
    """
    Atomically verifies sync_run_id ownership and commits prices inside an ACID transaction.
    Enforces:
    - Hard Rule 2 (Transactions Required): Standalone MongoDB without transaction support is rejected.
    - Hard Rule 3 (Observation Monotonicity): Older price observations never overwrite stored prices.
    """
    now = datetime.utcnow()
    
    # Rule 2: Standalone MongoDB is rejected in production. Transactions are strictly required.
    try:
        if not (client.is_primary or client.is_mongos):
            return False, "TRANSACTIONS_REQUIRED"
    except Exception:
        return False, "TRANSACTIONS_REQUIRED"

    wc_majority = WriteConcern(w="majority")
    
    with client.start_session() as session:
        try:
            with session.start_transaction(write_concern=wc_majority):
                # 1. Atomic claim check
                res = db.medicine_sync_state.with_options(write_concern=wc_majority).update_one(
                    {
                        "_id": med_id,
                        "sync_run_id": run_id,
                        "sync_status": "IN_PROGRESS"
                    },
                    {
                        "$set": {
                            "sync_status": "SUCCESS",
                            "sync_run_id": None,
                            "last_synced_at": now,
                            "last_sync_duration_ms": duration_ms,
                            "sync_failure_count": 0,
                            "last_failure_reason": None,
                            "next_sync_attempt_at": None,
                            "last_sync_attempt_at": now,
                            "platform_coverage": len(price_entries)
                        },
                        "$inc": {"version": 1}
                    },
                    session=session
                )
                if res.matched_count == 0:
                    session.abort_transaction()
                    return False, "OWNERSHIP_LOST_ABORTED"
                
                # 2. Write prices with Rule 3 (Observation Monotonicity)
                _write_prices_internal(
                    db, med_id, run_id, price_entries, history_rows, now,
                    session=session, dead_platforms=dead_platforms,
                )
                return True, "COMMITTED_TRANSACTION"
        except Exception as e:
            # The transaction context already aborts when its body raises.
            # Preserve the Atlas error so callers stop instead of retrying every item.
            if is_storage_quota_error(e):
                raise
            logger.error(f"Transaction aborted for {med_id}: {e}")
            return False, f"TRANSACTION_FAILED: {str(e)}"


def _write_prices_internal(
    db,
    med_id,
    run_id,
    price_entries,
    history_rows,
    now,
    session=None,
    dead_platforms=None,
):
    wc = WriteConcern(w="majority")
    for p in price_entries:
        # Rule 3: Observation Monotonicity Check
        existing_price = db.prices.find_one(
            {"medicine_id": med_id, "platform": p["platform"]},
            {"scraped_at": 1},
            session=session
        )
        if existing_price and existing_price.get("scraped_at"):
            if p["scraped_at"] <= existing_price["scraped_at"]:
                # Incoming observation is older than or equal to stored observation; reject overwrite
                continue

        p["sync_run_id"] = run_id
        p["updated_at"] = now
        db.prices.with_options(write_concern=wc).update_one(
            {"medicine_id": med_id, "platform": p["platform"]},
            {"$set": p},
            upsert=True,
            session=session
        )
    if price_entries:
        covered = {str(p.get("platform") or "").lower() for p in price_entries if p.get("platform")}
        excluded = covered | {str(dp or "").lower() for dp in (dead_platforms or ()) if dp}
        med_match = {"$in": [med_id, str(med_id)]} if isinstance(med_id, ObjectId) else med_id
        db.prices.with_options(write_concern=wc).update_many(
            {
                "medicine_id": med_match,
                "platform": {"$nin": sorted(excluded)},
                "$or": [
                    {"scraped_at": {"$lt": now}},
                    {"scraped_at": {"$exists": False}},
                    {"scraped_at": None},
                ],
            },
            {
                "$set": {
                    "in_stock": False,
                    "freshness_state": "stale_or_delisted",
                    "sync_run_id": run_id,
                    "updated_at": now,
                }
            },
            session=session,
        )
    if history_rows:
        for h in history_rows:
            h["sync_run_id"] = run_id
        db.price_history.with_options(write_concern=wc).insert_many(history_rows, session=session)


def mark_sync_failure(db, med_id, run_id: str, error_reason: str):
    """Marks task as failed or ready for backoff retry."""
    now = datetime.utcnow()
    claim = {"_id": med_id, "sync_run_id": run_id, "sync_status": "IN_PROGRESS"}
    state = db.medicine_sync_state.find_one(claim)
    if not state:
        return
        
    failures = state.get("sync_failure_count", 0) + 1
    new_status = "FAILED" if failures >= SYNC_MAX_FAILURES else "READY"
    
    db.medicine_sync_state.with_options(write_concern=WriteConcern(w="majority")).update_one(
        claim,
        {
            "$set": {
                "sync_status": new_status,
                "sync_run_id": None,
                "last_failure_reason": str(error_reason)[:500],
                "heartbeat_at": now,
                "last_sync_attempt_at": now,
                "next_sync_attempt_at": now + SYNC_RETRY_DELAY if new_status == "READY" else None,
            },
            "$inc": {"sync_failure_count": 1, "version": 1}
        }
    )
