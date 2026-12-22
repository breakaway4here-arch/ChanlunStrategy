#!/usr/bin/env python3
"""Recover recent wholly absent close dates from their original quote caches.

This finite maintenance step runs before daily selection. It uses no network
and leaves existing bars untouched. Each day passes the normal close ingestion
checks in a staging database before one transaction inserts the missing day.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from chanlun.identity import normalize_identity
from chanlun.market_close_snapshot import (
    _previous_trade_date,
    ingest_market_close_snapshot,
)
from chanlun.market_history_store import MarketHistoryStore


CN = timezone(timedelta(hours=8))


class CloseRecoveryError(ValueError):
    pass


def _stamp(value, day, ceiling=None):
    stamp = datetime.fromisoformat(str(value))
    if stamp.utcoffset() is None:
        raise CloseRecoveryError("cache_time_requires_timezone")
    stamp = stamp.astimezone(CN)
    if stamp.date().isoformat() != day or (ceiling and stamp > ceiling):
        raise CloseRecoveryError("cache_time_out_of_bounds")
    return stamp


def load_close_cache(path, day, now):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise CloseRecoveryError("missing_original_close_cache")
    raw = path.read_bytes()
    cache = json.loads(raw)
    if cache.get("schema_version") != 1:
        raise CloseRecoveryError("unsupported_close_cache")
    fetched_at = _stamp(cache.get("fetched_at"), day, now)
    if fetched_at.hour < 15:
        raise CloseRecoveryError("cache_is_not_a_close_snapshot")
    rows, info = cache.get("rows"), cache.get("diagnostics")
    if not isinstance(rows, list) or not isinstance(info, dict):
        raise CloseRecoveryError("invalid_close_cache")
    requested = cache.get("requested")
    if (type(requested) is not int or requested <= 0
            or len(rows) != requested or info.get("complete") is not True
            or type(info.get("requested")) is not int
            or type(info.get("unique")) is not int
            or info["requested"] != requested or info["unique"] != requested
            or cache.get("universe_source") not in ("eastmoney", "sina_hs_a")
            or info.get("universe_source") != cache["universe_source"]):
        raise CloseRecoveryError("close_cache_universe_incomplete")
    # The existing collector has both microsecond startup clocks and some
    # second-resolution completion clocks. Preserve those recorded facts and
    # allow only their same-second precision overlap, never a later second.
    started_at = _stamp(info.get("started_at"), day, now)
    if started_at > fetched_at and started_at.replace(microsecond=0) != fetched_at:
        raise CloseRecoveryError("cache_time_out_of_bounds")
    collection_ceiling = max(fetched_at, started_at)
    for field in ("as_of", "fetched_at"):
        _stamp(info.get(field), day, fetched_at)
    identities = set()
    for row in rows:
        if not isinstance(row, dict):
            raise CloseRecoveryError("invalid_quote_row")
        identity = normalize_identity(row)
        if identity.asset_type != "stock" or identity.key in identities:
            raise CloseRecoveryError("duplicate_or_nonstock_quote_identity")
        identities.add(identity.key)
        empty_unavailable = (
            row.get("quote_status") == "unavailable"
            and row.get("quote_source") is None and row.get("quote_asof") is None
            and all(row.get(field) is None for field in
                    ("open", "high", "low", "current_price", "prev_close", "volume", "amount"))
        )
        if empty_unavailable:
            continue
        if row.get("quote_source") not in ("eastmoney", "sina", "tencent"):
            raise CloseRecoveryError("missing_original_quote_source")
        _stamp(row.get("quote_asof"), day, fetched_at)
    return rows, info, collection_ceiling, hashlib.sha256(raw).hexdigest()


def _accepted_close_result(result):
    """Keep the daily entry point's additional pending-identity coverage gate."""
    if result.get("status") == "complete":
        return True
    if result.get("status") != "partial" or result.get("reason") != "identity_migration_pending":
        return False

    def count(field):
        try:
            value = float(result.get(field))
            return int(value) if math.isfinite(value) and value >= 0 and value.is_integer() else None
        except (ValueError, TypeError, OverflowError):
            return None

    numerator, denominator = count("coverage_numerator"), count("coverage_denominator")
    pending = count("identity_pending_rows")
    codes = result.get("identity_pending_codes")
    try:
        minimum = float(result.get("minimum_coverage"))
    except (ValueError, TypeError, OverflowError):
        return False
    if (numerator is None or denominator is None or denominator <= 0
            or numerator > denominator or pending is None or pending <= 0
            or not math.isfinite(minimum) or not .90 <= minimum <= 1
            or not isinstance(codes, list)):
        return False
    return (len({str(code) for code in codes if str(code)}) == pending
            and numerator + pending <= denominator
            and numerator / denominator >= minimum
            and result.get("meets_minimum_coverage") is True)


def _brief_diagnostics(result):
    return {key: result[key] for key in (
        "status", "reason", "report_date", "previous_trade_date", "requested", "unique",
        "written", "valid_bar_count", "coverage", "coverage_numerator", "coverage_denominator",
        "minimum_coverage", "meets_minimum_coverage", "identity_pending_rows",
        "skipped_unquoted", "skipped_missing_factor", "acquired_at",
    ) if key in result}


def _stock_bar_count(connection, day, final_only=False):
    return connection.execute(
        "SELECT COUNT(*) FROM bars_day b JOIN instruments i "
        "ON i.instrument_id=b.instrument_id WHERE i.asset_type='stock' "
        "AND b.ts=?" + (" AND b.is_final=1 AND b.adjustment='qfq'" if final_only else ""),
        (day,),
    ).fetchone()[0]


def discover_gaps(db_path, as_of, max_days):
    """Find the missing continuous tail, stopping at an existing final day."""
    gaps = []
    with MarketHistoryStore(db_path, readonly=True) as store:
        day = as_of
        for _ in range(max_days + 1):
            day = _previous_trade_date(day, store)
            if day is None:
                raise CloseRecoveryError("previous_trade_calendar_unavailable")
            if _stock_bar_count(store.connection, day, final_only=True):
                return list(reversed(gaps))
            if len(gaps) >= max_days:
                raise CloseRecoveryError("close_gap_exceeds_bounded_window")
            if _stock_bar_count(store.connection, day):
                raise CloseRecoveryError("existing_nonfinal_day_requires_audited_repair")
            gaps.append(day)
    raise CloseRecoveryError("close_anchor_unavailable")


def _copy_rows(target, table, rows):
    if not rows:
        return
    columns = list(rows[0].keys())
    target.executemany(
        "INSERT INTO {} ({}) VALUES ({})".format(
            table, ",".join(columns), ",".join("?" for _ in columns)
        ),
        [tuple(row[column] for column in columns) for row in rows],
    )


def _seed_stage(source, stage_path, day, previous_day):
    with MarketHistoryStore(stage_path) as stage:
        with stage.connection:
            for table in ("instruments", "bar_table_settings", "trade_calendar"):
                _copy_rows(stage.connection, table, source.execute(
                    "SELECT * FROM " + table
                ).fetchall())
            _copy_rows(stage.connection, "bars_day", source.execute(
                "SELECT * FROM bars_day WHERE ts=?", (previous_day,)
            ).fetchall())
            # Copy the exact metadata read by the normal ingestion function,
            # plus prior records cited by its unresolved positive-risk checks.
            metadata = source.execute(
                "SELECT m.* FROM stock_meta_asof m JOIN "
                "(SELECT instrument_id, MAX(as_of) AS latest FROM stock_meta_asof "
                "WHERE as_of<=? GROUP BY instrument_id) x "
                "ON m.instrument_id=x.instrument_id AND m.as_of=x.latest", (day,)
            ).fetchall()
            records = {(r["instrument_id"], r["as_of"]): r for r in metadata}
            for row in metadata:
                for evidence in json.loads(row["metadata_json"]).get("risk_conflicts", []):
                    key = (row["instrument_id"], evidence.get("previous_meta_as_of"))
                    if key not in records:
                        prior = source.execute(
                            "SELECT * FROM stock_meta_asof WHERE instrument_id=? AND as_of=?",
                            key,
                        ).fetchone()
                        if prior is not None:
                            records[key] = prior
            _copy_rows(stage.connection, "stock_meta_asof", list(records.values()))


def recover_day(db_path, day, rows, info, fetched_at):
    """Validate and append one absent date without overwriting any source row."""
    uri = "file:{}?mode=rw".format(quote(str(Path(db_path).resolve()), safe="/"))
    source = sqlite3.connect(uri, uri=True, timeout=5)
    source.row_factory = sqlite3.Row
    try:
        source.execute("PRAGMA foreign_keys=ON")
        source.execute("BEGIN IMMEDIATE")
        if _stock_bar_count(source, day):
            raise CloseRecoveryError("target_day_changed_or_already_exists")
        with MarketHistoryStore(db_path, readonly=True) as store:
            previous_day = _previous_trade_date(day, store)
        if not previous_day or not _stock_bar_count(source, previous_day, final_only=True):
            raise CloseRecoveryError("previous_close_anchor_unavailable")
        with tempfile.TemporaryDirectory(prefix="chanlun-close-recovery-") as temporary:
            stage_path = Path(temporary) / "stage.sqlite"
            _seed_stage(source, stage_path, day, previous_day)
            result = ingest_market_close_snapshot(
                stage_path, day, lambda **_kwargs: (rows, info), generated_at=fetched_at
            )
            if (not _accepted_close_result(result)
                    or result.get("meets_minimum_coverage") is not True
                    or result.get("minimum_coverage", 0) < 0.90
                    or result.get("written", 0) <= 0):
                raise CloseRecoveryError("original_close_gate_rejected:" + json.dumps(_brief_diagnostics(result)))
            with MarketHistoryStore(stage_path, readonly=True) as stage:
                instrument_ids = {row[0] for row in source.execute(
                    "SELECT instrument_id FROM instruments"
                )}
                _copy_rows(source, "instruments", [r for r in stage.connection.execute(
                    "SELECT * FROM instruments"
                ) if r["instrument_id"] not in instrument_ids])
                if not source.execute(
                        "SELECT 1 FROM bar_table_settings WHERE table_name='bars_day'").fetchone():
                    _copy_rows(source, "bar_table_settings", stage.connection.execute(
                        "SELECT * FROM bar_table_settings WHERE table_name='bars_day'"
                    ).fetchall())
                _copy_rows(source, "bars_day", stage.connection.execute(
                    "SELECT b.* FROM bars_day b JOIN instruments i "
                    "ON b.instrument_id=i.instrument_id "
                    "WHERE i.asset_type='stock' AND b.ts=?", (day,)
                ).fetchall())
                # A prior task may already have recorded risk metadata for the
                # date. Retain it byte-for-byte and add only absent keys.
                existing_meta = {r[0] for r in source.execute(
                    "SELECT instrument_id FROM stock_meta_asof WHERE as_of=?", (day,)
                )}
                _copy_rows(source, "stock_meta_asof", [r for r in stage.connection.execute(
                    "SELECT * FROM stock_meta_asof WHERE as_of=?", (day,)
                ) if r["instrument_id"] not in existing_meta])
            source.commit()
            return result
    finally:
        if source.in_transaction:
            source.rollback()
        source.close()


def recover_close_gaps(db_path, cache_dir, as_of, max_days=10, now=None):
    now = now or datetime.now(CN)
    now = now.astimezone(CN)
    receipt = {"status": "ready", "as_of": as_of, "recovered": [], "pending": []}
    try:
        if not 1 <= max_days <= 20:
            raise CloseRecoveryError("invalid_max_days")
        date = datetime.strptime(as_of, "%Y-%m-%d").date()
        if date.isoformat() != as_of or date > now.date():
            raise CloseRecoveryError("invalid_as_of_date")
        gaps = discover_gaps(db_path, as_of, max_days)
        receipt["pending"] = gaps[:]
        for day in gaps:
            path = Path(cache_dir) / ("quotes-" + day + ".json")
            rows, info, stamp, digest = load_close_cache(path, day, now)
            result = recover_day(db_path, day, rows, info, stamp)
            receipt["recovered"].append({"date": day, "cache_sha256": digest,
                "written": result["written"], "coverage": result["coverage"],
                "diagnostics": _brief_diagnostics(result)})
            receipt["pending"].remove(day)
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as error:
        receipt.update(status="blocked", reason=str(error), error_type=type(error).__name__)
    return receipt


def main(argv=None):
    from config import MARKET_HISTORY_DB_PATH
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=MARKET_HISTORY_DB_PATH)
    parser.add_argument("--cache-dir")
    parser.add_argument("--date", "--as-of", dest="as_of", default=datetime.now(CN).date().isoformat())
    parser.add_argument("--max-days", type=int, default=10)
    parser.add_argument("--maintenance", "--remote-repair", action="store_true",
                        help="maintain recent partial/nonfinal dates and isolated 120-session holes")
    parser.add_argument("--readonly", action="store_true")
    parser.add_argument("--max-seconds", type=float, default=240)
    parser.add_argument("--max-requests", type=int, default=36)
    parser.add_argument("--deadline", help="timezone-aware absolute maintenance deadline")
    args = parser.parse_args(argv)
    cache_dir = args.cache_dir or Path(args.db).resolve().parent / "full_market_quotes"
    if args.maintenance or args.readonly:
        from chanlun.close_gap_maintenance import maintain_close_gaps
        result = maintain_close_gaps(args.db, cache_dir, args.as_of,
            recent_days=args.max_days, readonly=args.readonly, maintenance=args.maintenance,
            max_seconds=args.max_seconds, max_requests=args.max_requests, deadline=args.deadline)
    else:
        result = recover_close_gaps(args.db, cache_dir, args.as_of, args.max_days)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["status"] == "ready" else 2


if __name__ == "__main__":
    raise SystemExit(main())
