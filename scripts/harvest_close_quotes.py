#!/usr/bin/env python3
"""Preserve current-day close quotes when formal report execution is blocked."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import signal
import sys
import tempfile

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

CN = timezone(timedelta(hours=8))


class HarvestDeadline(BaseException):
    """Escape provider exception handlers when the whole job's budget expires."""


@contextmanager
def acquisition_deadline(seconds=180):
    def expired(_signum, _frame):
        raise HarvestDeadline()

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def harvest_close_quotes(db_path, cache_dir, trade_date, *, now=None, fetcher=None):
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
    from chanlun.quote_sources import valid_quote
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
        rows, diagnostics = fetcher(
            return_diagnostics=True, db_path=db_path, cache_dir=Path(temporary),
        )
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
    return 0 if result["status"] == "cache_saved" else 2


if __name__ == "__main__":
    raise SystemExit(main())
