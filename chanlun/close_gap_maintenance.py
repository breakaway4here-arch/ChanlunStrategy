"""Finite daily-history maintenance before selection, with row-level isolation."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import sqlite3
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .identity import normalize_identity
from .industry_metadata import _is_a_share_identity
from .market_close_snapshot import _previous_trade_date, _raw_quote
from .market_history_store import (MarketHistoryStore, preserve_previous_quote_risk,
                                   quote_stock_risk)
from .quote_sources import valid_quote


CN = timezone(timedelta(hours=8))
PRICE_FIELDS = ("open", "high", "low", "close")
BAR_FIELDS = ("ts", "open", "high", "low", "close", "volume", "amount",
    "volume_unit", "volume_raw_unit", "volume_source", "amount_unit", "amount_source",
    "amount_available", "adjustment", "is_final", "source_batch", "ingest_run_id")


def _usable(row):
    try:
        values = [float(row[k]) for k in PRICE_FIELDS + ("volume", "amount")]
        op, hi, lo, close, volume, amount = values
        return (row["is_final"] == 1 and row["adjustment"] == "qfq"
            and all(math.isfinite(v) for v in values) and min(values[:4]) > 0
            and volume >= 0 and amount >= 0 and hi >= max(op, lo, close)
            and lo <= min(op, hi, close))
    except (TypeError, ValueError, KeyError, OverflowError):
        return False


def _get_bar(connection, iid, day):
    row = connection.execute("SELECT * FROM bars_day WHERE instrument_id=? AND ts=?",
                             (iid, day)).fetchone()
    return dict(row) if row is not None else None


def scan_window(db_path, as_of, recent_days=10, lookback=120):
    """Discover recent gaps and older isolated gaps in one readonly snapshot."""
    with MarketHistoryStore(db_path, readonly=True) as store:
        connection = store.connection
        connection.execute("BEGIN")
        dates, cursor = [], as_of
        for _ in range(lookback + 1):
            cursor = _previous_trade_date(cursor, store)
            if cursor is None:
                break
            dates.append(cursor)
        if not dates:
            raise ValueError("previous_trade_calendar_unavailable")
        previous_day = dates[0]
        universe = store.list_instruments(asset_type="stock")
        canonical = [row for row in universe if _is_a_share_identity(row)]
        pending_identity_count = sum(str(r.get("exchange")) == "SZ" and
            str(r.get("code", "")).startswith(("4", "8", "92")) for r in universe
            if not _is_a_share_identity(r))
        identities = {r["instrument_id"]: normalize_identity(r).key for r in canonical}
        rows = connection.execute("SELECT instrument_id,ts,is_final,adjustment,open,high,low,close,volume,amount "
            "FROM bars_day WHERE ts>=? AND ts<?", (dates[-1], as_of))
        final, present, invalid_final = set(), set(), set()
        for row in rows:
            key = (row["instrument_id"], row["ts"])
            present.add(key)
            if _usable(row):
                final.add(key)
            elif row["is_final"] == 1:
                invalid_final.add(key)
        # Listing/first-observation boundaries avoid repeatedly requesting
        # sessions before an instrument existed in this repository.
        first = dict(connection.execute("SELECT instrument_id,MIN(ts) FROM bars_day GROUP BY instrument_id"))
        targets, unrepairable = {}, []
        usable_dates = dates[:lookback]
        for iid, identity in identities.items():
            start = first.get(iid)
            if start is None:
                unrepairable.append({"identity_key": identity, "date": previous_day,
                                     "reason": "no_canonical_history_anchor"})
                continue
            for offset, day in enumerate(usable_dates):
                key = (iid, day)
                if key in final:
                    continue
                if start is None or day < start:
                    continue
                if key in invalid_final:
                    unrepairable.append({"identity_key": identity, "date": day,
                                         "reason": "invalid_final_requires_audited_repair"})
                    continue
                older = offset >= recent_days
                left = dates[offset + 1] if offset + 1 < len(dates) else None
                right = dates[offset - 1] if offset else None
                if older and (not left or not right or (iid, left) not in final or (iid, right) not in final):
                    unrepairable.append({"identity_key": identity, "date": day,
                        "reason": "older_gap_requires_verified_boundary_group"})
                    continue
                targets.setdefault(day, []).append({"instrument_id": iid, "identity_key": identity,
                    "date": day, "older_isolated": older, "previous_date": left,
                    "right_date": right, "has_previous_anchor": (iid, left) in final,
                    "kind": "nonfinal" if key in present else "missing"})
        denominator = len(canonical) + pending_identity_count
        numerator = sum((iid, previous_day) in final for iid in identities)
        date_counts = {}
        for iid, day in final:
            if iid in identities:
                date_counts[day] = date_counts.get(day, 0) + 1
        return {"targets": targets, "unrepairable": unrepairable,
            "previous_date": previous_day, "coverage_numerator": numerator,
            "coverage_denominator": denominator,
            "coverage": numerator / denominator if denominator else 0,
            "identity_pending_rows": pending_identity_count,
            "window_start": usable_dates[-1], "recent_days": recent_days,
            "date_coverage": {d: date_counts.get(d, 0) / denominator if denominator else 0 for d in usable_dates}}


def _atomic_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def _cache_candidates(db_path, cache_dir, day, targets, now, deadline=None):
    from scripts.recover_close_gaps import load_close_cache
    rows, _info, stamp, digest = load_close_cache(
        Path(cache_dir) / ("quotes-" + day + ".json"), day, now)
    quotes = {normalize_identity(row).key: row for row in rows}
    bars, pending, right_maps = [], [], {}
    with MarketHistoryStore(db_path, readonly=True) as store:
        store.connection.execute("BEGIN")
        for target in targets:
            if deadline is not None and time.monotonic() >= deadline:
                break
            identity = target["identity_key"]
            row = quotes.get(identity)
            iid = target["instrument_id"]
            old = _get_bar(store.connection, iid, day)
            if old and old["is_final"] == 1:
                continue
            previous = _get_bar(store.connection, iid, target["previous_date"])
            quote = _raw_quote(row) if row else None
            if (not previous or not _usable(previous) or not row or row.get("quote_status") != "valid"
                    or not valid_quote(row, stamp) or not quote):
                pending.append(identity)
                continue
            factor = float(previous["close"]) / quote["prev_close"]
            bar = {key: quote[key] * factor for key in PRICE_FIELDS}
            anchors = [previous]
            if target["older_isolated"]:
                # An older hole is repaired only if the following independently
                # stored day also agrees with the cache's price scale.
                try:
                    right_date = target["right_date"]
                    if right_date not in right_maps:
                        right_rows, _, right_stamp, _ = load_close_cache(Path(cache_dir) /
                            ("quotes-" + right_date + ".json"), right_date, now)
                        right_maps[right_date] = ({normalize_identity(r).key: r for r in right_rows}, right_stamp)
                    right_map, right_stamp = right_maps[right_date]
                    right_quote = right_map[identity]
                    right = _get_bar(store.connection, iid, target["right_date"])
                    right_raw = _raw_quote(right_quote)
                    inferred = float(right["close"]) / right_raw["close"] * right_raw["prev_close"]
                    if (not _usable(right) or right_quote.get("quote_status") != "valid" or not valid_quote(right_quote, right_stamp)
                            or not math.isclose(bar["close"], inferred, rel_tol=.002, abs_tol=.002)):
                        raise ValueError("right_anchor_conflict")
                    anchors.append(right)
                except (ValueError, TypeError, KeyError, OSError, StopIteration):
                    pending.append(identity)
                    continue
            source = row["quote_source"]
            bar.update(instrument_id=iid, ts=day, volume=quote["volume"], amount=quote["amount"],
                volume_unit="hands", volume_raw_unit=row.get("volume_raw_unit") or "hands",
                volume_source=source, amount_unit="CNY", amount_source=source,
                amount_available=quote["amount"] > 0, adjustment="qfq", is_final=True,
                source_batch="official_close_snapshot:" + source, ingest_run_id=None,
                expected_old=old, anchors=anchors, identity_key=identity,
                quote_row=row, quote_fact_time=stamp.isoformat())
            bars.append(bar)
    return bars, {"cache_sha256": digest, "pending_count": len(pending)}


def apply_candidates(db_path, day, bars, deadline=None, source_evidence=None):
    """Recheck exact source/anchor rows and preserve every existing final row."""
    changed, conflicts = 0, []
    if not bars:
        return {"written": 0, "conflicts": []}
    audit_dir = Path(db_path).resolve().parent / "close-maintenance-audit"
    audit_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    audit_path = audit_dir / (day + "-" + os.urandom(12).hex() + ".json")
    audit = {"status": "prepared", "date": day, "db": str(Path(db_path).resolve()),
        "prepared_at": datetime.now(CN).isoformat(), "source_evidence": source_evidence or {},
        "plan": [{"identity_key": b.get("identity_key"), "expected_old": b.get("expected_old"),
                  "proposed": {k: b[k] for k in BAR_FIELDS if k in b},
                  "anchors": b.get("anchors"), "quote_row": b.get("quote_row")}
                 for b in bars], "applied": []}
    _atomic_json(audit_path, audit)
    with MarketHistoryStore(db_path) as store:
        connection = store.connection
        connection.execute("BEGIN IMMEDIATE")
        try:
            seen = set()
            for bar in bars:
                if deadline is not None and time.monotonic() >= deadline:
                    break
                iid = bar["instrument_id"]
                if iid in seen:
                    raise ValueError("duplicate_repair_candidate")
                seen.add(iid)
                identity = connection.execute("SELECT * FROM instruments WHERE instrument_id=?", (iid,)).fetchone()
                if (identity is None or not _is_a_share_identity(dict(identity))
                        or normalize_identity(dict(identity)).key != bar.get("identity_key")
                        or bar.get("ts") != day or not _usable(bar)):
                    conflicts.append(iid)
                    continue
                old = _get_bar(connection, iid, day)
                if old and old["is_final"] == 1:
                    continue
                anchors = bar.get("anchors") or []
                provenance_ok = ((bar.get("source_batch") == "ongoing:iwencai_verified"
                                  and len(anchors) >= 3)
                    or (str(bar.get("source_batch", "")).startswith("official_close_snapshot:")
                        and bar.get("quote_row", {}).get("quote_status") == "valid"))
                if ("expected_old" not in bar or old != bar["expected_old"] or not anchors
                        or not provenance_ok
                        or any(not _usable(anchor) or anchor.get("instrument_id") != iid
                               or _get_bar(connection, iid, anchor["ts"]) != anchor for anchor in anchors)):
                    conflicts.append(iid)
                    continue
                fields = {key: bar[key] for key in BAR_FIELDS if key in bar}
                old_meta = connection.execute("SELECT * FROM stock_meta_asof WHERE instrument_id=? AND as_of=?", (iid, day)).fetchone()
                changed += store.upsert_bars("day", iid, [fields], adjustment="qfq")
                actual = _get_bar(connection, iid, day)
                if actual is None or any(actual.get(key) != value for key, value in fields.items()):
                    raise ValueError("repair_write_readback_mismatch")
                # Historical provider bars carry no newly verified risk flags.
                # Only original quote evidence may add risk metadata. Keep
                # existing dated metadata and prior positives intact.
                if bar.get("quote_row") and not connection.execute(
                        "SELECT 1 FROM stock_meta_asof WHERE instrument_id=? AND as_of=?", (iid, day)).fetchone():
                    previous = store.query_stock_meta(iid, as_of=day) or {}
                    risk = preserve_previous_quote_risk(quote_stock_risk(bar["quote_row"],
                        dict(identity), bar["quote_fact_time"]), previous, dict(identity), bar["quote_fact_time"])
                    previous.pop("as_of", None)
                    previous.update(risk)
                    store.upsert_stock_meta(iid, day, previous)
                new_meta = connection.execute("SELECT * FROM stock_meta_asof WHERE instrument_id=? AND as_of=?", (iid, day)).fetchone()
                audit["applied"].append({"instrument_id": iid, "old": old,
                    "new": actual,
                    "old_metadata": dict(old_meta) if old_meta is not None else None,
                    "new_metadata": dict(new_meta) if new_meta is not None else None})
            # The durable prepared receipt already contains exact before/after
            # values if the process ends between SQLite commit and finalization.
            _atomic_json(audit_path, audit)
            connection.commit()
        except BaseException as error:
            connection.rollback()
            audit.update(status="failed", error_type=type(error).__name__, error=str(error))
            try:
                _atomic_json(audit_path, audit)
            except OSError:
                pass
            raise
    audit.update(status="committed" if changed else "no_changes", written=changed,
        conflicts=conflicts, committed_at=datetime.now(CN).isoformat())
    result = {"written": changed, "conflicts": conflicts, "audit_path": str(audit_path)}
    try:
        _atomic_json(audit_path, audit)
    except OSError:
        result["audit_status"] = "prepared_receipt_requires_commit_readback"
    return result


def _state_read(path):
    try:
        payload = json.loads(Path(path).read_text())
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError):
        return {}


def _refresh_targets(db_path, day, targets):
    if not targets:
        return []
    previous = targets[0]["previous_date"]
    with MarketHistoryStore(db_path, readonly=True) as store:
        rows = store.connection.execute("SELECT instrument_id,ts,is_final,adjustment,open,high,low,close,volume,amount "
            "FROM bars_day WHERE ts IN (?,?)", (day, previous)).fetchall()
        present = {r["instrument_id"]: r for r in rows if r["ts"] == day}
        anchors = {r["instrument_id"] for r in rows if r["ts"] == previous and _usable(r)}
        return [dict(t, has_previous_anchor=t["instrument_id"] in anchors)
                for t in targets if t["instrument_id"] not in present
                or present[t["instrument_id"]]["is_final"] != 1]


def _current_coverage(db_path, day, denominator):
    with MarketHistoryStore(db_path, readonly=True) as store:
        rows = store.connection.execute("SELECT b.*,i.asset_type,i.exchange,i.code FROM bars_day b "
            "JOIN instruments i ON i.instrument_id=b.instrument_id WHERE b.ts=? AND i.asset_type='stock'", (day,))
        numerator = sum(_usable(row) and _is_a_share_identity(dict(row)) for row in rows)
    return numerator / denominator if denominator else 0


def maintain_close_gaps(db_path, cache_dir, as_of, *, now=None, recent_days=10,
                        maintenance=True, readonly=False, max_seconds=240,
                        max_requests=36, deadline=None, fetcher=None):
    """Return exit readiness separately from local historical repair progress."""
    now = (now or datetime.now(CN)).astimezone(CN)
    receipt = {"status": "blocked", "as_of": as_of, "recovered": [], "pending": [], "requests": 0}
    deadline_mono = time.monotonic() + max(0, min(float(max_seconds), 1200))
    if deadline:
        stamp = datetime.fromisoformat(str(deadline))
        if stamp.utcoffset() is None:
            raise ValueError("deadline_requires_timezone")
        deadline_mono = min(deadline_mono, time.monotonic() + max(0, (stamp - now).total_seconds()))
    lock = None
    state_path = Path(cache_dir) / "close-maintenance-state.json"
    try:
        if (datetime.strptime(as_of, "%Y-%m-%d").date().isoformat() != as_of
                or as_of > now.date().isoformat() or not 1 <= recent_days <= 20
                or not 0 <= max_requests <= 120):
            raise ValueError("invalid_maintenance_arguments")
        # The runtime preclose entry must remain readonly even if a caller
        # accidentally supplies a maintenance flag at 14:45.
        readonly = readonly or (as_of == now.date().isoformat() and now.hour == 14 and now.minute >= 40)
        receipt["readonly"] = readonly
        if not readonly:
            lock = open(Path(db_path).resolve().parent / "close-maintenance.lock", "a")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                receipt["reason"] = "maintenance_already_running"
                readonly = True
                receipt["readonly"] = True
        state = _state_read(state_path)
        attempts = state.get("attempts", {})
        scan = scan_window(db_path, as_of, recent_days)
        receipt.update(previous_date=scan["previous_date"], window_start=scan["window_start"])
        # Recent dates have priority, in chronological order so each following
        # date receives the repaired canonical previous close.
        recent_cut = {day for day, targets in scan["targets"].items()
                      if any(not t["older_isolated"] for t in targets)}
        ordered = sorted(day for day in scan["targets"] if day in recent_cut)
        ordered += sorted((day for day in scan["targets"] if day not in recent_cut), reverse=True)
        # Apply local facts chronologically before remote scheduling. A fair
        # remote cursor must never reorder a cache's previous-close chain.
        for day in ordered:
            if readonly or time.monotonic() >= deadline_mono:
                break
            try:
                targets = _refresh_targets(db_path, day, scan["targets"][day])
                if not targets:
                    continue
                candidates, diagnostic = _cache_candidates(db_path, cache_dir, day, targets, now, deadline_mono)
                applied = apply_candidates(db_path, day, candidates, deadline_mono,
                    {str(Path(cache_dir) / ("quotes-" + day + ".json")): diagnostic["cache_sha256"]})
                if applied["written"]:
                    receipt["recovered"].append({"date": day, "source": "close_cache", **applied, **diagnostic})
            except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
                pass  # The remote pass records failed sources and remaining work.
        urgent_dates = [d for d in ordered if scan["date_coverage"].get(d, 0) < .90] if scan["coverage"] < .90 else []
        routine = [d for d in ordered if d not in urgent_dates]
        cursor = state.get("cursor")
        if cursor in routine:
            position = routine.index(cursor) + 1
            routine = routine[position:] + routine[:position]
        active_day = state.get("active_day")
        if active_day in routine:
            routine.remove(active_day)
            routine.insert(0, active_day)
        ordered = urgent_dates + routine
        last_attempted = cursor
        for day in ordered:
            if readonly or time.monotonic() >= deadline_mono:
                receipt.setdefault("skipped", []).append({"date": day,
                    "reason": "readonly" if readonly else "deadline_exhausted"})
                break
            # Re-read after earlier dates were repaired, rebuilding readiness
            # rather than retaining pre-repair exclusion decisions.
            targets = _refresh_targets(db_path, day, scan["targets"].get(day, []))
            if not targets:
                continue
            errors = []
            try:
                candidates, diagnostic = _cache_candidates(db_path, cache_dir, day, targets, now, deadline_mono)
                applied = apply_candidates(db_path, day, candidates, deadline_mono,
                    {str(Path(cache_dir) / ("quotes-" + day + ".json")): diagnostic["cache_sha256"]})
                if applied["written"]:
                    receipt["recovered"].append({"date": day, "source": "close_cache", **applied, **diagnostic})
            except (ValueError, TypeError, KeyError, OSError, sqlite3.Error) as error:
                errors.append(str(error))
            if not maintenance or time.monotonic() >= deadline_mono:
                continue
            targets = _refresh_targets(db_path, day, targets)
            # Lack of any canonical history is recorded without a recurring
            # full-market network request. Existing nonfinal rows and isolated
            # holes remain eligible when the provider can prove their scale.
            targets = [t for t in targets if t["has_previous_anchor"]]
            if not targets:
                receipt.setdefault("skipped", []).append({"date": day, "reason": "no_usable_previous_anchor"})
                continue
            keys = sorted(t["identity_key"] for t in targets)
            signature = hashlib.sha256(json.dumps(keys).encode()).hexdigest()
            attempt = attempts.get(day, {})
            if (attempt.get("signature") == signature and attempt.get("retry_after", "") > now.isoformat()):
                receipt.setdefault("skipped", []).append({"date": day, "reason": "source_cooldown"})
                continue
            prerequisite_missing = _current_coverage(db_path, scan["previous_date"], scan["coverage_denominator"]) < .90
            necessary_system_gap = prerequisite_missing and _current_coverage(
                db_path, day, scan["coverage_denominator"]) < .90
            if prerequisite_missing and not necessary_system_gap:
                receipt.setdefault("skipped", []).append({"date": day, "reason": "requests_reserved_for_prerequisite"})
                continue
            allowance = max_requests - receipt["requests"]
            if not necessary_system_gap:
                spent_today = sum(a.get("routine_requests", 0) for a in attempts.values()
                    if a.get("request_date") == now.date().isoformat())
                allowance = min(max(0, 24 - spent_today), allowance)
            if allowance <= 0:
                receipt.setdefault("skipped", []).append({"date": day, "reason": "request_budget_exhausted"})
                continue
            if fetcher is None:
                from .iwencai_daily_repair import fetch_daily_repair
                provider = fetch_daily_repair
            else:
                provider = fetcher
            try:
                last_attempted = day
                response = provider(db_path, day, cache_dir=cache_dir, identity_keys=keys,
                    now=now, deadline=deadline_mono, max_requests=allowance)
                diagnostics = response.get("diagnostics", {})
                used = diagnostics.get("requests", 0)
                if type(used) is not int or used < 0 or used > allowance:
                    raise ValueError("invalid_provider_request_count")
                receipt["requests"] += used
                applied = apply_candidates(db_path, day, response.get("bars", []), deadline_mono,
                    response.get("source_pages", {}))
                if applied["written"]:
                    receipt["recovered"].append({"date": day, "source": "iwencai", **applied})
                spent_today = attempt.get("daily_requests", 0) if attempt.get("request_date") == now.date().isoformat() else 0
                prior_routine = attempt.get("routine_requests", 0) if attempt.get("request_date") == now.date().isoformat() else 0
                attempts[day] = {"signature": signature, "last_attempt_at": now.isoformat(),
                    "requests": used, "status": diagnostics.get("status"),
                    "request_date": now.date().isoformat(), "daily_requests": spent_today + used,
                    "routine_requests": prior_routine + (0 if necessary_system_gap else used),
                    "retry_after": (now + timedelta(hours=24)).isoformat()
                        if diagnostics.get("pages_complete") and not applied["written"] else ""}
                active_day = day if not diagnostics.get("pages_complete") else None
            except (ValueError, TypeError, KeyError, OSError, sqlite3.Error) as error:
                errors.append(str(error))
                # Reserve the passed allowance on unknown failures so another
                # date cannot silently spend the same request budget twice.
                receipt["requests"] = min(max_requests, receipt["requests"] + allowance)
                attempts[day] = {"signature": signature, "status": "failed",
                    "last_attempt_at": now.isoformat(), "retry_after": (now + timedelta(hours=1)).isoformat()}
            if errors:
                receipt.setdefault("issues", []).append({"date": day, "reasons": errors[:2]})
        final = scan_window(db_path, as_of, recent_days)
        receipt.update(coverage_numerator=final["coverage_numerator"],
            coverage_denominator=final["coverage_denominator"], coverage=final["coverage"],
            pending=[{"date": day, "count": len(targets),
                      "sample": [t["identity_key"] for t in targets[:5]]}
                     for day, targets in sorted(final["targets"].items())],
            unrepairable_final_count=sum(t["reason"] == "invalid_final_requires_audited_repair" for t in final["unrepairable"]),
            deferred_count=len(final["unrepairable"]),
            deferred_reasons=sorted({t["reason"] for t in final["unrepairable"]}))
        receipt["status"] = "ready" if final["coverage"] >= .90 else "blocked"
        if receipt["status"] == "blocked":
            receipt["reason"] = "previous_close_coverage_below_floor"
        if not readonly:
            _atomic_json(state_path, {"as_of": as_of, "checked_at": now.isoformat(),
                "attempts": attempts, "pending": final["targets"], "cursor": last_attempted,
                "active_day": active_day,
                "unrepairable": final["unrepairable"], "summary": receipt})
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error) as error:
        receipt.update(status="blocked", reason=str(error), error_type=type(error).__name__)
    finally:
        if lock is not None:
            lock.close()
    return receipt
