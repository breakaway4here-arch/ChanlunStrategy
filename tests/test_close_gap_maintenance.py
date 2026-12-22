import copy
import json
import sqlite3
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from chanlun.close_gap_maintenance import (CN, _cache_candidates, apply_candidates,
                                         maintain_close_gaps, scan_window)
from chanlun.market_history_store import MarketHistoryStore
from tests import test_recover_close_gaps as fixtures


class CloseGapMaintenanceTests(unittest.TestCase):
    snapshot = fixtures.RecoverCloseGapsTests.snapshot
    cache = fixtures.RecoverCloseGapsTests.cache
    write_cache = fixtures.RecoverCloseGapsTests.write_cache
    setUp = fixtures.RecoverCloseGapsTests.setUp

    def seed(self, day, ids=(1, 2), final=True, close=5.2):
        with MarketHistoryStore(self.db) as store:
            for iid in ids:
                store.upsert_bars("day", iid, [{"ts": day, "open": close,
                    "high": close + .1, "low": close - .1, "close": close,
                    "volume": 100, "amount": 10000 * close, "volume_unit": "hands",
                    "amount_unit": "CNY", "adjustment": "qfq", "is_final": final,
                    "source_batch": "fixture"}])

    def maintain(self, as_of="2026-07-21", **kwargs):
        kwargs.setdefault("max_requests", 0)
        kwargs.setdefault("now", self.now)
        return maintain_close_gaps(self.db, self.root, as_of, **kwargs)

    def test_partial_middle_date_is_repaired_despite_healthy_latest_date(self):
        self.seed("2026-07-17", (1,), close=99)
        self.seed("2026-07-20")
        before = self.snapshot()
        self.cache("2026-07-17")
        result = self.maintain()
        self.assertEqual(result["status"], "ready", result)
        self.assertEqual(result["pending"], [])
        self.assertEqual(result["recovered"][0]["written"], 1)
        for old in before["bars_day"]:
            self.assertIn(old, self.snapshot()["bars_day"])
        with sqlite3.connect(self.db) as connection:
            self.assertEqual(connection.execute("SELECT close FROM bars_day WHERE instrument_id=2 AND ts='2026-07-17'").fetchone()[0], 5.1)

    def test_nonfinal_is_replaced_only_with_valid_fresh_source_values(self):
        self.seed("2026-07-17", (2,), final=False, close=123)
        self.seed("2026-07-20")
        no_source = self.maintain()
        self.assertEqual(no_source["status"], "ready")
        with sqlite3.connect(self.db) as connection:
            self.assertEqual(connection.execute("SELECT close,is_final FROM bars_day WHERE ts='2026-07-17'").fetchone(), (123, 0))
        self.cache("2026-07-17")
        result = self.maintain()
        self.assertEqual(result["status"], "ready")
        with sqlite3.connect(self.db) as connection:
            self.assertEqual(connection.execute("SELECT close,is_final FROM bars_day WHERE ts='2026-07-17' AND instrument_id=2").fetchone(), (5.1, 1))
        audits = [json.loads(p.read_text()) for p in (self.root / "close-maintenance-audit").glob("*.json")]
        records = [r for a in audits for r in a["applied"] if r["instrument_id"] == 2]
        self.assertEqual(records[0]["old"]["close"], 123)
        self.assertEqual(records[0]["old"]["is_final"], 0)
        self.assertEqual(records[0]["new"]["close"], 5.1)
        self.assertEqual(records[0]["new"]["is_final"], 1)
        self.assertEqual(audits[0]["status"], "committed")
        self.assertTrue(audits[0]["source_evidence"])

    def test_missing_day_is_recovered_then_next_cache_uses_new_anchor(self):
        self.cache("2026-07-17")
        self.cache("2026-07-20", previous=10.2, current=10.4)
        result = self.maintain()
        self.assertEqual(result["status"], "ready", result)
        self.assertEqual([d["date"] for d in result["recovered"]], ["2026-07-17", "2026-07-20"])
        self.assertEqual(result["pending"], [])

    def test_healthy_row_is_saved_while_other_unavailable_row_remains_pending(self):
        self.seed("2026-07-17")
        data = self.cache("2026-07-20", previous=10.2, current=10.4)
        data["rows"][1]["quote_status"] = "unavailable"
        self.write_cache("2026-07-20", data)
        result = self.maintain()
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual(result["coverage"], .5)
        self.assertEqual(result["recovered"][0]["written"], 1)
        self.assertEqual(result["pending"][0]["count"], 1)

    def test_readonly_preclose_never_writes_bars_lock_state_or_requests(self):
        self.cache("2026-07-17")
        before, files = self.snapshot(), set(self.root.iterdir())
        called = []
        result = self.maintain(now=datetime(2026, 7, 21, 14, 45, tzinfo=CN),
            max_requests=36, fetcher=lambda *a, **k: called.append(True))
        self.assertTrue(result["readonly"])
        self.assertEqual(called, [])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(set(self.root.iterdir()), files)

    def test_older_isolated_hole_checks_right_cache_once_for_all_stocks(self):
        self.seed("2026-07-20", close=5.2)
        self.cache("2026-07-17")
        self.cache("2026-07-20", previous=10.2, current=10.4)
        from scripts import recover_close_gaps
        original = recover_close_gaps.load_close_cache
        calls = []
        def counted(path, *args):
            calls.append(str(path))
            return original(path, *args)
        scan = scan_window(self.db, "2026-07-21", recent_days=1)
        with patch.object(recover_close_gaps, "load_close_cache", counted):
            bars, _ = _cache_candidates(self.db, self.root, "2026-07-17", scan["targets"]["2026-07-17"], self.now)
        self.assertEqual(len(bars), 2)
        self.assertEqual(sum(p.endswith("quotes-2026-07-20.json") for p in calls), 1)

    def test_older_adjacent_holes_are_explicitly_deferred(self):
        self.seed("2026-07-21")
        result = self.maintain(as_of="2026-07-22", recent_days=1,
            now=datetime(2026, 7, 22, 15, 5, tzinfo=CN))
        self.assertEqual(result["status"], "ready")
        self.assertIn("older_gap_requires_verified_boundary_group", result["deferred_reasons"])
        state = json.loads((self.root / "close-maintenance-state.json").read_text())
        self.assertTrue(any(r["date"] == "2026-07-17" for r in state["unrepairable"]))

    def test_concurrent_final_write_and_changed_anchor_are_preserved(self):
        self.cache("2026-07-17")
        targets = scan_window(self.db, "2026-07-21")["targets"]["2026-07-17"]
        bars, _ = _cache_candidates(self.db, self.root, "2026-07-17", targets, self.now)
        self.seed("2026-07-17", (1,), close=88)
        self.seed("2026-07-16", (2,), close=66)
        before = self.snapshot()
        result = apply_candidates(self.db, "2026-07-17", bars)
        self.assertEqual(result["written"], 0)
        self.assertEqual(result["conflicts"], [2])
        self.assertEqual(self.snapshot(), before)

    def test_sql_failure_rolls_back_all_new_rows(self):
        self.cache("2026-07-17")
        targets = scan_window(self.db, "2026-07-21")["targets"]["2026-07-17"]
        bars, _ = _cache_candidates(self.db, self.root, "2026-07-17", targets, self.now)
        with sqlite3.connect(self.db) as connection:
            connection.execute("CREATE TRIGGER injected BEFORE INSERT ON bars_day WHEN NEW.ts='2026-07-17' AND NEW.instrument_id=2 BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(sqlite3.Error):
            apply_candidates(self.db, "2026-07-17", bars)
        self.assertEqual(self.snapshot(), self.original)
        audit = json.loads(next((self.root / "close-maintenance-audit").glob("*.json")).read_text())
        self.assertEqual(audit["status"], "failed")

    def test_remote_prioritizes_necessary_day_over_earlier_healthy_partial_day(self):
        self.seed("2026-07-17", (1,))
        # Two registered stocks make the older partial date below 90%. Add
        # enough healthy stocks that one old hole is local while 20th is absent.
        with MarketHistoryStore(self.db) as store:
            for n in range(3, 12):
                iid = store.upsert_instrument("stock", "SH", "600" + str(n).zfill(3))
                for day in ("2026-07-16", "2026-07-17"):
                    store.upsert_bars("day", iid, [{"ts": day, "open": 5,"high":5.1,"low":4.9,"close":5,"volume":100,"amount":50000,"adjustment":"qfq","is_final":True}])
        calls = []
        def provider(db, day, **kwargs):
            calls.append((day, kwargs["max_requests"]))
            return {"bars": [], "diagnostics": {"requests": kwargs["max_requests"], "pages_complete": True, "status": "pending"}}
        result = self.maintain(max_requests=36, fetcher=provider)
        self.assertEqual(calls, [("2026-07-20", 36)])
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(any(s["reason"] == "requests_reserved_for_prerequisite" for s in result["skipped"]))

    def test_remote_cooldown_and_daily_budget_persist_across_calls(self):
        self.seed("2026-07-20")
        calls = []
        def provider(db, day, **kwargs):
            calls.append((day, kwargs["max_requests"]))
            return {"bars": [], "diagnostics": {"requests": 24, "pages_complete": True, "status": "pending"}}
        first = self.maintain(max_requests=36, fetcher=provider)
        second = self.maintain(max_requests=36, fetcher=provider)
        self.assertEqual(first["status"], "ready")
        self.assertEqual(second["status"], "ready")
        self.assertEqual(calls, [("2026-07-17", 24)])
        self.assertTrue(any(s["reason"] == "source_cooldown" for s in second["skipped"]))

    def test_small_eligible_deficit_below_floor_gets_prerequisite_budget(self):
        self.seed("2026-07-17")
        self.seed("2026-07-20", (1,))
        with MarketHistoryStore(self.db) as store:
            for n in range(3, 12):
                iid = store.upsert_instrument("stock", "SH", "600" + str(n).zfill(3))
                for day in ("2026-07-16", "2026-07-17", "2026-07-20"):
                    store.upsert_bars("day", iid, [{"ts":day,"open":5,"high":5.1,"low":4.9,"close":5,
                        "volume":100,"amount":50000,"adjustment":"qfq","is_final":True}])
            store.upsert_instrument("stock", "SH", "600999")  # No proven canonical history.
        calls = []
        def provider(db, day, **kwargs):
            calls.append((day, kwargs["identity_keys"], kwargs["max_requests"]))
            return {"bars": [], "diagnostics": {"requests": 0, "pages_complete": False}}
        result = self.maintain(max_requests=36, fetcher=provider)
        self.assertEqual(result["coverage"], 10 / 12)
        self.assertEqual(calls, [("2026-07-20", ["stock|SZ|000001"], 36)])

    def test_partial_page_group_continues_with_remaining_daily_budget(self):
        self.seed("2026-07-20")
        calls = []
        def provider(db, day, **kwargs):
            calls.append((day, kwargs["max_requests"]))
            return {"bars": [], "diagnostics": {"requests": 12,
                "pages_complete": len(calls) == 2, "status": "pending"}}
        self.maintain(max_requests=36, fetcher=provider)
        self.maintain(max_requests=36, fetcher=provider)
        self.maintain(max_requests=36, fetcher=provider)
        self.assertEqual(calls, [("2026-07-17", 24), ("2026-07-17", 12)])


if __name__ == "__main__":
    unittest.main()
