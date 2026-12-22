"""Bounded historical daily acquisition with verified canonical price alignment.

This module returns proposed rows and the exact database anchors it read. Its
caller owns coverage gates, concurrency checks and the missing-only transaction.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import stat
import subprocess
import tempfile
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from .identity import normalize_identity
from .industry_metadata import _is_a_share_identity
from .market_close_snapshot import _previous_trade_date
from .preclose_schedule import _SSE_2026_CLOSED

CN = timezone(timedelta(hours=8))
PRICE_FIELDS = ("开盘价", "最高价", "最低价", "收盘价")
BAR_FIELDS = ("open", "high", "low", "close")
PAGE_LIMIT = 500
COOLDOWN_SECONDS = 300


class RepairUnavailable(ValueError):
    pass


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":"))


def _sha(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=".page-")
    try:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(_json(value))
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def resolve_runner(explicit=None):
    """Resolve the owned wrapper without reading credentials or shell profiles."""
    supplied = explicit or os.environ.get("CHANLUN_IWENCAI_RUNNER")
    if supplied:
        candidates = [Path(supplied)]
    else:
        candidates = [parent / "scripts" / "run_iwencai_skill.sh"
                      for parent in list(Path(__file__).resolve().parents)[1:5]]
    for candidate in candidates:
        if not candidate.is_absolute():
            raise RepairUnavailable("runner_path_must_be_absolute")
        try:
            resolved = candidate.resolve(strict=True)
            mode = resolved.stat()
        except OSError:
            continue
        if (stat.S_ISREG(mode.st_mode) and mode.st_uid in (0, os.getuid())
                and not mode.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
                and os.access(resolved, os.R_OK)):
            return resolved
        raise RepairUnavailable("unsafe_runner_file")
    raise RepairUnavailable("runner_unavailable")


def _stop_process(process):
    # Keep the wrapper in the maintenance runner's process group so its hard
    # deadline also reaches this child. The owned wrapper execs the API CLI.
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _request(runner, query, page, limit, timeout):
    command = ["/bin/zsh", str(runner), "hithink-market-query", "--query", query,
               "--page", str(page), "--limit", str(limit), "--timeout",
               str(max(1, int(math.ceil(timeout))))]
    process = subprocess.Popen(command, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, start_new_session=False)
    try:
        raw, _stderr = process.communicate(timeout=timeout)
        if process.returncode:
            raise RepairUnavailable("provider_cli_failed")
        return json.loads(raw)
    except subprocess.TimeoutExpired:
        raise RepairUnavailable("provider_timeout")
    finally:
        _stop_process(process)


def _chinese(day):
    value = datetime.strptime(day, "%Y-%m-%d")
    return "{}年{}月{}日".format(value.year, value.month, value.day)


def queries(first, day):
    interval = _chinese(first) + "至" + _chinese(day)
    fields = [interval + "每日前复权" + name for name in PRICE_FIELDS]
    fields += [interval + "每日" + name for name in ("成交量", "成交额")]
    return {
        "range": "沪深京A股，" + "，".join(fields),
        "single": "沪深京A股，" + _chinese(day)
                  + "不复权收盘价、成交量、成交额、涨跌幅，股票代码从小到大排序",
    }


def _integer(value):
    if isinstance(value, bool) or str(value) != str(int(value)):
        raise RepairUnavailable("invalid_page_integer")
    return int(value)


def _validate_page(body, query, page, limit, expected=None):
    if not isinstance(body, dict) or body.get("success") is not True:
        raise RepairUnavailable("provider_unsuccessful")
    if body.get("query") != query:
        raise RepairUnavailable("query_mismatch")
    total = _integer(body.get("code_count"))
    if (not 0 <= total <= 10000 or (expected is not None and total != expected)
            or _integer(body.get("page")) != page
            or _integer(body.get("limit")) != limit):
        raise RepairUnavailable("pagination_mismatch")
    rows = body.get("datas")
    remaining = max(0, total - (page - 1) * limit)
    if (not isinstance(rows, list) or len(rows) != min(limit, remaining)
            or _integer(body.get("returned_count")) != len(rows)
            or type(body.get("has_more")) is not bool
            or body["has_more"] != (page * limit < total)):
        raise RepairUnavailable("incomplete_page")
    seen = set()
    for row in rows:
        try:
            code, exchange = row["股票代码"].split(".")
            identity = normalize_identity(code=code, exchange=exchange, asset_type="stock")
            if not _is_a_share_identity(identity.as_dict()) or identity.key in seen:
                raise ValueError("invalid identity")
        except (KeyError, AttributeError, TypeError, ValueError):
            raise RepairUnavailable("invalid_or_duplicate_identity")
        seen.add(identity.key)
    return total


def _invalidate_pages(directory):
    for path in directory.glob("[0-9][0-9].json"):
        path.rename(path.with_suffix(".invalid-" + str(time.time_ns())))


def _load_pages(query, cache_dir, now, deadline, budget, fetcher, evidence):
    directory = cache_dir / hashlib.sha256(query.encode()).hexdigest()
    all_rows = {}
    total = None
    failure = directory / "failure.json"
    # A source cohort can change between days. Resume only pages acquired on
    # the same Shanghai date, preserving old evidence before starting again.
    for cached in directory.glob("[0-9][0-9].json"):
        try:
            stamp = datetime.fromisoformat(json.loads(cached.read_bytes())["fetched_at"])
            if stamp.utcoffset() is None or stamp.astimezone(CN).date() != now.astimezone(CN).date():
                _invalidate_pages(directory)
                break
        except (OSError, ValueError, KeyError, TypeError):
            _invalidate_pages(directory)
            break
    for page in range(1, 22):
        if time.monotonic() >= deadline:
            raise RepairUnavailable("deadline_exhausted")
        path = directory / ("{:02}.json".format(page))
        body = None
        if path.exists():
            try:
                if path.is_symlink():
                    raise ValueError("symlink page")
                saved = json.loads(path.read_bytes())
                stamp = datetime.fromisoformat(saved["fetched_at"])
                if (saved["schema_version"] != 1 or saved["query"] != query
                        or stamp.utcoffset() is None or stamp > now
                        or saved["response_sha256"] != _sha(saved["response"])):
                    raise ValueError("invalid cached page")
                body = saved["response"]
                _validate_page(body, query, page, PAGE_LIMIT, total)
            except (OSError, KeyError, ValueError, TypeError, OverflowError):
                # Preserve the rejected bytes and permit a bounded fresh request.
                path.rename(path.with_suffix(".invalid-" + str(time.time_ns())))
                body = None
        if body is None:
            if failure.exists():
                try:
                    blocked_until = datetime.fromisoformat(json.loads(failure.read_bytes())["retry_after"])
                    if blocked_until.utcoffset() is not None and blocked_until > now:
                        raise RepairUnavailable("provider_cooldown")
                except RepairUnavailable:
                    raise
                except (OSError, KeyError, TypeError, ValueError):
                    # A damaged failure marker must not block recovery forever.
                    failure.rename(failure.with_suffix(".invalid-" + str(time.time_ns())))
            if budget["requests"] >= budget["limit"]:
                raise RepairUnavailable("request_budget_exhausted")
            if fetcher is None:
                raise RepairUnavailable("runner_unavailable")
            timeout = min(budget["timeout"], deadline - time.monotonic())
            if timeout <= 0:
                raise RepairUnavailable("deadline_exhausted")
            budget["requests"] += 1
            try:
                body = fetcher(query, page, PAGE_LIMIT, timeout)
                if isinstance(body, bytes):
                    body = json.loads(body)
                _validate_page(body, query, page, PAGE_LIMIT, total)
            except Exception as exc:
                if isinstance(exc, RepairUnavailable) and str(exc) == "pagination_mismatch":
                    _invalidate_pages(directory)
                reason = str(exc) if isinstance(exc, RepairUnavailable) else "provider_request_failed"
                _atomic_json(failure, {"retry_after": (now + timedelta(seconds=COOLDOWN_SECONDS)).isoformat(),
                                       "reason": reason})
                raise RepairUnavailable(reason)
            _atomic_json(path, {"schema_version": 1, "query": query,
                                "fetched_at": now.isoformat(), "response": body,
                                "response_sha256": _sha(body)})
        total = _validate_page(body, query, page, PAGE_LIMIT, total)
        evidence[str(path)] = _sha(body)
        for row in body["datas"]:
            identity = row["股票代码"]
            if identity in all_rows:
                _invalidate_pages(directory)
                _atomic_json(failure, {"retry_after": (now + timedelta(seconds=COOLDOWN_SECONDS)).isoformat(),
                                       "reason": "duplicate_identity_across_pages"})
                raise RepairUnavailable("duplicate_identity_across_pages")
            all_rows[identity] = row
        if not body["has_more"]:
            if len(all_rows) != total:
                raise RepairUnavailable("incomplete_universe")
            return all_rows
    raise RepairUnavailable("page_budget_exhausted")


def _number(value):
    if isinstance(value, bool):
        raise RepairUnavailable("invalid_number")
    number = float(value)
    if not math.isfinite(number):
        raise RepairUnavailable("nonfinite_number")
    return number


def _value(row, field, day):
    suffix = "[" + day.replace("-", "") + "]"
    aliases = (field + "_前复权", field) if field in PRICE_FIELDS else (field,)
    values = [_number(row[name + suffix]) for name in aliases if name + suffix in row]
    if not values or len(set(values)) != 1:
        raise RepairUnavailable("field_missing_or_conflict:" + field + suffix)
    return values[0]


def _valid_ohlc(values):
    opening, high, low, close = values
    return 0 < low <= min(opening, close) <= max(opening, close) <= high


def _read_snapshot(db_path, day, now, identity_keys):
    path = Path(db_path).resolve(strict=True)
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        store = SimpleNamespace(connection=connection)
        parsed = datetime.strptime(day, "%Y-%m-%d").date()
        flags = connection.execute("SELECT exchange,is_open FROM trade_calendar "
                                   "WHERE trade_date=? AND exchange IN ('SH','SZ')", (day,)).fetchall()
        if flags:
            if len(flags) != 2 or any(row["is_open"] != 1 for row in flags):
                raise RepairUnavailable("target_session_unavailable")
        elif parsed.year != 2026 or parsed.weekday() >= 5 or day in _SSE_2026_CLOSED:
            raise RepairUnavailable("target_session_unavailable")
        previous = _previous_trade_date(day, store)
        if previous is None:
            raise RepairUnavailable("calendar_unavailable")
        days = [previous]
        while len(days) < 4:
            value = _previous_trade_date(days[-1], store)
            if value is None:
                raise RepairUnavailable("calendar_unavailable")
            days.append(value)
        days.reverse()
        registry = {}
        for row in connection.execute("SELECT * FROM instruments WHERE asset_type='stock'"):
            record = dict(row)
            if not _is_a_share_identity(record):
                continue
            identity = normalize_identity(record)
            registry[identity.key] = record
        old = defaultdict(dict)
        for row in connection.execute(
                "SELECT b.*,i.exchange,i.code FROM bars_day b JOIN instruments i "
                "USING(instrument_id) WHERE i.asset_type='stock' AND b.ts>=? "
                "AND b.ts<=? AND b.is_final=1 AND b.adjustment='qfq'", (days[0], previous)):
            record = dict(row)
            if not _is_a_share_identity(record):
                continue
            identity = normalize_identity(record)
            record.pop("exchange"); record.pop("code")
            old[identity.key][record["ts"]] = record
        targets = {row["instrument_id"]: dict(row) for row in connection.execute(
            "SELECT * FROM bars_day WHERE ts=?", (day,))}
    scope = set(old) if identity_keys is None else set(identity_keys)
    if any(key not in registry for key in scope):
        raise RepairUnavailable("unknown_target_identity")
    return registry, old, targets, days, scope


def fetch_daily_repair(db_path, day, *, cache_dir, identity_keys=None, now=None,
                       deadline=None, max_requests=12, request_timeout=20,
                       runner=None, fetcher=None):
    """Return canonical proposals, exact old rows, anchors and pending reasons.

    ``deadline`` is an absolute ``time.monotonic()`` value. Cached pages survive
    bounded runs. ``fetcher(query, page, limit, timeout)`` supports offline replay.
    """
    now = now or datetime.now(CN)
    diagnostics = {"status": "pending", "date": str(day), "requests": 0,
                   "pages_complete": False, "verified": 0, "pending": {},
                   "skipped_final": 0, "source_counts": {}, "reasons": {}}
    evidence = {}
    budget = {"limit": max_requests, "requests": 0, "timeout": request_timeout}
    deadline = time.monotonic() + 75 if deadline is None else deadline
    try:
        if (now.utcoffset() is None or datetime.strptime(day, "%Y-%m-%d").date().isoformat() != day
                or day > now.astimezone(CN).date().isoformat()
                or (day == now.astimezone(CN).date().isoformat() and now.astimezone(CN).hour < 15)
                or type(max_requests) is not int or not 0 <= max_requests <= 120
                or isinstance(request_timeout, bool) or not 0 < request_timeout <= 60
                or not math.isfinite(deadline)):
            raise RepairUnavailable("invalid_scope_or_budget")
        registry, old, targets, days, scope = _read_snapshot(db_path, day, now, identity_keys)
        needed = {key for key in scope if not targets.get(registry[key]["instrument_id"], {}).get("is_final")}
        diagnostics["skipped_final"] = len(scope) - len(needed)
        if not needed:
            diagnostics.update(status="verified", pages_complete=True)
            return {"bars": [], "diagnostics": diagnostics, "source_pages": evidence}
        if fetcher is None:
            try:
                wrapper = resolve_runner(runner)
                fetcher = lambda query, page, limit, timeout: _request(wrapper, query, page, limit, timeout)
            except RepairUnavailable:
                fetcher = None
        requests = queries(days[0], day)
        sources = {kind: _load_pages(query, Path(cache_dir), now, deadline, budget, fetcher, evidence)
                   for kind, query in requests.items()}
        diagnostics["pages_complete"] = True
        diagnostics["source_counts"] = {kind: len(rows) for kind, rows in sources.items()}
        bars = []
        reasons = Counter()
        for key in sorted(needed):
            try:
                instrument = registry[key]
                provider_key = instrument["code"] + "." + instrument["exchange"]
                source, single = sources["range"][provider_key], sources["single"][provider_key]
                series = old[key]
                anchor = series[days[-1]]
                factor = anchor["close"] / _value(source, "收盘价", days[-1])
                if not math.isfinite(factor) or factor <= 0:
                    raise RepairUnavailable("invalid_price_factor")
                anchors = []
                for stamp in days:
                    if stamp not in series:
                        continue
                    row = series[stamp]
                    prices = [_value(source, field, stamp) for field in PRICE_FIELDS]
                    if not _valid_ohlc(prices):
                        raise RepairUnavailable("anchor_invalid_ohlc")
                    if max(abs(prices[index] * factor - row[field])
                           for index, field in enumerate(BAR_FIELDS)) > .012:
                        raise RepairUnavailable("anchor_price_conflict")
                    shares, amount = _value(source, "成交量", stamp), _value(source, "成交额", stamp)
                    if row["volume_unit"] != "hands" or row["volume"] <= 0 or shares <= 0:
                        raise RepairUnavailable("anchor_volume_unknown")
                    error = abs(shares / 100 / row["volume"] - 1)
                    if row["amount_available"] and row["amount"] > 0:
                        error = max(error, abs(amount / row["amount"] - 1))
                    if error > .005:
                        raise RepairUnavailable("anchor_quantity_conflict")
                    anchors.append(row)
                if len(anchors) < 3 or anchors[-1]["ts"] != days[-1]:
                    raise RepairUnavailable("anchor_history_insufficient")
                prices = [_value(source, field, day) for field in PRICE_FIELDS]
                if not _valid_ohlc(prices):
                    raise RepairUnavailable("target_invalid_ohlc")
                if prices != [_value(single, field, day) for field in PRICE_FIELDS]:
                    raise RepairUnavailable("range_and_single_date_conflict")
                shares, amount = _value(source, "成交量", day), _value(source, "成交额", day)
                if shares <= 0 or amount <= 0:
                    raise RepairUnavailable("target_no_trade")
                if shares != _value(single, "成交量", day) or amount != _value(single, "成交额", day):
                    raise RepairUnavailable("target_quantity_sources_conflict")
                raw_close = _number(single["收盘价_不复权[" + day.replace("-", "") + "]"])
                if raw_close <= 0:
                    raise RepairUnavailable("invalid_raw_close")
                raw_prices = [value * raw_close / prices[3] for value in prices]
                if not raw_prices[2] * .99 - .01 <= amount / shares <= raw_prices[1] * 1.01 + .01:
                    raise RepairUnavailable("target_amount_volume_price_conflict")
                bars.append({"instrument_id": instrument["instrument_id"], "identity_key": key,
                    "ts": day, **{field: prices[index] * factor for index, field in enumerate(BAR_FIELDS)},
                    "volume": shares / 100, "amount": amount, "adjustment": "qfq", "is_final": 1,
                    "source_batch": "ongoing:iwencai_verified", "ingest_run_id": None,
                    "updated_at": now.isoformat(), "volume_unit": "hands", "volume_raw_unit": "shares",
                    "volume_source": "iwencai", "amount_unit": "CNY", "amount_source": "iwencai",
                    "amount_available": 1, "expected_old": targets.get(instrument["instrument_id"]),
                    "anchors": anchors, "price_basis": {"factor": factor, "mapping": "positive_scale"}})
            except (ValueError, TypeError, KeyError, ZeroDivisionError) as exc:
                reason = str(exc) if isinstance(exc, RepairUnavailable) else "source_or_anchor_unavailable"
                diagnostics["pending"][key] = reason
                reasons[reason] += 1
        diagnostics.update(status=("verified" if not diagnostics["pending"] else "partial" if bars else "pending"),
                           verified=len(bars), requests=budget["requests"], reasons=dict(reasons))
        return {"bars": bars, "diagnostics": diagnostics, "source_pages": evidence}
    except (OSError, ValueError, TypeError, KeyError, OverflowError, sqlite3.Error) as exc:
        reason = str(exc) if isinstance(exc, RepairUnavailable) else "source_or_snapshot_unavailable"
        diagnostics.update(reason=reason, requests=budget["requests"])
        return {"bars": [], "diagnostics": diagnostics, "source_pages": evidence}
