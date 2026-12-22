#!/usr/bin/env python3
"""Preserve current-day close quotes when formal report execution is blocked."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import time

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

CN = timezone(timedelta(hours=8))


class HarvestDeadline(BaseException):
    """Escape provider exception handlers when the whole job's budget expires."""

    def __init__(self, outer_deadline=False):
        super().__init__()
        self.outer_deadline = outer_deadline


@contextmanager
def acquisition_deadline(seconds=180):
    def expired(_signum, _frame):
        raise HarvestDeadline(outer_deadline=old_timer[0] > 0 and old_timer[0] <= seconds)

    previous = signal.signal(signal.SIGALRM, expired)
    old_timer = signal.getitimer(signal.ITIMER_REAL)
    started = time.monotonic()
    signal.setitimer(signal.ITIMER_REAL, min(seconds, old_timer[0]) if old_timer[0] > 0 else seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if old_timer[0] > 0:
            signal.setitimer(signal.ITIMER_REAL, max(.001, old_timer[0] - (time.monotonic() - started)), old_timer[1])


def same_day_inventory(raw, trade_date, now):
    """Read original complete identities while discarding every price/time fact."""
    from chanlun.quote_sources import symbol

    cache = json.loads(raw)
    info = cache.get("diagnostics", {})
    stamp = datetime.fromisoformat(cache["fetched_at"])
    rows, requested = cache.get("rows"), cache.get("requested")
    if (stamp.utcoffset() is None or stamp.astimezone(CN).date().isoformat() != trade_date
            or stamp > now or cache.get("schema_version") != 1
            or cache.get("universe_source") not in ("eastmoney", "sina_hs_a")
            or info.get("complete") is not True
            or info.get("universe_source") != cache["universe_source"]
            or type(requested) is not int or requested <= 0 or not isinstance(rows, list)
            or len(rows) != requested or info.get("requested") != requested
            or info.get("unique") != requested):
        raise ValueError("original same-day complete inventory required")
    for key in ("as_of", "fetched_at", "started_at"):
        point = datetime.fromisoformat(info[key])
        if (point.utcoffset() is None or point.astimezone(CN).date().isoformat() != trade_date
                or point > now or point.replace(microsecond=0) > stamp.replace(microsecond=0)):
            raise ValueError("invalid original inventory time")
    keep = ("asset_type", "exchange", "code", "name", "industry", "listed_date", "is_st", "delisting_risk")
    identities = []
    seen = set()
    for original in rows:
        code = symbol(original)
        if code in seen:
            raise ValueError("duplicate inventory identity")
        seen.add(code)
        identities.append({key: original[key] for key in keep if key in original})
    provenance = {"source": "cached_universe", "original_universe_source": cache["universe_source"],
                  "original_fetched_at": cache["fetched_at"], "original_sha256": hashlib.sha256(raw).hexdigest(),
                  "requested": requested}
    return identities, provenance


def fetch_cached_inventory_quotes(inventory, provenance, *, db_path, cache_dir, now=None, session=None):
    """Reuse only known identities and request new quotes from existing providers."""
    from chanlun.quote_sources import fetch_quotes
    import requests

    def inventory_only(**_kwargs):
        return inventory, {"complete": True, "requested": len(inventory), "unique": len(inventory)}

    own_session = session is None
    session = session or requests.Session()
    session.trust_env = False
    try:
        rows, info = fetch_quotes(inventory_only, session=session, now=now,
                                  db_path=db_path, cache_dir=cache_dir)
    finally:
        if own_session:
            session.close()
    info["inventory_reuse"] = dict(provenance)
    info["universe_source"] = provenance["original_universe_source"]
    for attempt in info.get("attempts", []):
        if attempt.get("source") == "eastmoney":
            attempt["source"] = "cached_universe"
    # The original collector's schema distinguishes inventory source from each
    # quote source. Retain its source enum for readers, with explicit provenance.
    target = Path(cache_dir) / ("quotes-" + (now or datetime.now(CN)).date().isoformat() + ".json")
    if target.is_file():
        cached = json.loads(target.read_text(encoding="utf-8"))
        cached["diagnostics"] = info
        cached["universe_source"] = info["universe_source"]
        cached["inventory_reuse"] = dict(provenance)
        target.write_text(json.dumps(cached, ensure_ascii=False), encoding="utf-8")
    return rows, info


def harvest_close_quotes(db_path, cache_dir, trade_date, *, now=None, fetcher=None, fallback_fetcher=None):
    from chanlun.preclose_schedule import is_trading_day

    current = now or datetime.now(CN)
    if current.utcoffset() is None:
        raise ValueError("timezone-aware collection time required")
    current = current.astimezone(CN)
    parsed = datetime.strptime(trade_date, "%Y-%m-%d").date()
    if (parsed.isoformat() != trade_date or parsed != current.date()
            or current.hour < 15 or not is_trading_day(trade_date, db_path)):
        return {"status": "blocked_date_or_session", "trade_date": trade_date}

    # This import opens only HTTP sessions. K-line repositories are lazy and
    # this function never calls their read/write/refresh entry points.
    if fetcher is None:
        from chanlun.data_fetcher import fetch_full_market_quotes
        fetcher = fetch_full_market_quotes
    from chanlun.quote_sources import valid_quote, symbol
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / ("quotes-" + trade_date + ".json")
    if target.is_symlink():
        raise ValueError("quote cache target must be a regular file")
    old_bytes = target.read_bytes() if target.exists() else None
    # Provider collection uses a private copy so an empty/incomplete result or
    # its best-effort disk writer cannot replace a usable close cache.
    with tempfile.TemporaryDirectory(prefix=".close-harvest-", dir=cache_dir) as temporary:
        candidate = Path(temporary) / target.name
        if old_bytes is not None:
            candidate.write_bytes(old_bytes)
        try:
            with acquisition_deadline(90):
                rows, diagnostics = fetcher(
                    return_diagnostics=True, db_path=db_path, cache_dir=Path(temporary),
                )
        except (Exception, HarvestDeadline) as error:
            if isinstance(error, HarvestDeadline) and error.outer_deadline:
                raise
            rows, diagnostics = [], {"complete": False, "error_type": type(error).__name__}
        reused_inventory = False
        if not diagnostics.get("complete") and old_bytes is not None:
            try:
                identities, provenance = same_day_inventory(old_bytes, trade_date, current)
            except (ValueError, TypeError, KeyError):
                identities = None
            if identities:
                if candidate.exists():
                    candidate.unlink()
                selected_fallback = fallback_fetcher or fetch_cached_inventory_quotes
                rows, diagnostics = selected_fallback(identities, provenance, db_path=db_path,
                                                      cache_dir=Path(temporary), now=now)
                reused_inventory = True
        if not diagnostics.get("complete") or not candidate.is_file():
            return {"status": "cache_unavailable", "trade_date": trade_date,
                    "complete_inventory": bool(diagnostics.get("complete"))}
        cached = json.loads(candidate.read_text(encoding="utf-8"))
        stamp = datetime.fromisoformat(cached["fetched_at"])
        finished = datetime.now(CN) if now is None else current
        if (stamp.utcoffset() is None or stamp.astimezone(CN).date() != parsed
                or stamp.astimezone(CN).hour < 15 or stamp > finished
                or stamp < current.replace(microsecond=0)
                or finished.date() != parsed or cached.get("schema_version") != 1
                or cached.get("rows") != rows or cached.get("diagnostics") != diagnostics
                or cached.get("fetched_at") != diagnostics.get("fetched_at")
                or cached.get("universe_source") != diagnostics.get("universe_source")
                or cached.get("universe_source") not in ("eastmoney", "sina_hs_a")
                or cached.get("requested") != len(rows)
                or diagnostics.get("requested") != len(rows)
                or diagnostics.get("unique") != len(rows)):
            return {"status": "cache_unavailable", "trade_date": trade_date}
        valid_count = sum(1 for row in rows if valid_quote(row, finished)
                          and datetime.fromisoformat(row["quote_asof"]) <= stamp)
        if valid_count < 1 or valid_count != diagnostics.get("valid_quotes"):
            return {"status": "cache_unavailable", "trade_date": trade_date}
        if target.is_symlink() or (target.read_bytes() if target.exists() else None) != old_bytes:
            return {"status": "cache_changed_during_collection", "trade_date": trade_date}
        previous_valid = set()
        if reused_inventory and old_bytes is not None:
            previous_valid = {symbol(row) for row in json.loads(old_bytes)["rows"]
                              if valid_quote(row, finished)
                              and datetime.fromisoformat(row["quote_asof"]) <= finished}
        current_valid = {symbol(row) for row in rows if valid_quote(row, finished)
                         and datetime.fromisoformat(row["quote_asof"]) <= stamp}
        regressed = bool(previous_valid - current_valid)
        if reused_inventory and (valid_count / len(rows) < .90 or regressed):
            partial_dir = cache_dir / "partial-close-evidence"
            partial_dir.mkdir(exist_ok=True)
            evidence = partial_dir / (trade_date + "-" + stamp.strftime("%H%M%S") + ".json")
            os.replace(candidate, evidence)
            return {"status": "existing_cache_preserved" if regressed and len(previous_valid) / len(rows) >= .90 else "partial_cache_saved",
                    "trade_date": trade_date,
                    "cache_path": str(evidence), "requested": len(rows), "valid_quotes": valid_count,
                    "previous_valid_quotes": len(previous_valid), "lost_previous_quotes": len(previous_valid - current_valid),
                    "canonical_cache_unchanged": True, "formal_db_written": False, "report_generated": False}
        os.replace(candidate, target)
    return {"status": "cache_saved", "trade_date": trade_date,
            "cache_path": str(target), "requested": len(rows),
            "valid_quotes": valid_count,
            "formal_db_written": False, "report_generated": False}


def main(argv=None):
    from config import MARKET_HISTORY_DB_PATH

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", default=datetime.now(CN).date().isoformat())
    parser.add_argument("--db", default=MARKET_HISTORY_DB_PATH)
    parser.add_argument("--cache-dir")
    args = parser.parse_args(argv)
    cache_dir = args.cache_dir or str(Path(args.db).parent / "full_market_quotes")
    try:
        with acquisition_deadline():
            result = harvest_close_quotes(args.db, cache_dir, args.date)
    except HarvestDeadline:
        result = {"status": "acquisition_deadline", "trade_date": args.date}
    except Exception as exc:
        result = {"status": "cache_unavailable", "trade_date": args.date,
                  "error_type": type(exc).__name__}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in ("cache_saved", "existing_cache_preserved") else 2


if __name__ == "__main__":
    raise SystemExit(main())
