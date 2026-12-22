import copy
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from chanlun.market_history_store import MarketHistoryStore
from scripts.recover_close_gaps import CN, _accepted_close_result, load_close_cache, recover_close_gaps


class RecoverCloseGapsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.db = self.root / "market.sqlite"
        self.now = datetime(2026, 7, 21, 15, 5, tzinfo=CN)
        with MarketHistoryStore(self.db) as store:
            for code, exchange in (("600000", "SH"), ("000001", "SZ")):
                instrument = store.upsert_instrument("stock", exchange, code, name="原名称")
                store.upsert_bars("day", instrument, [{
                    "ts": "2026-07-16", "open": 5, "high": 5.1, "low": 4.9,
                    "close": 5, "volume": 100, "amount": 50000,
                    "adjustment": "qfq", "is_final": True,
                }])
                store.upsert_stock_meta(instrument, "2026-07-16", {"is_st": True,
                    "delisting_risk": False, "risk_source": "tencent",
                    "risk_as_of": "2026-07-16T15:00:00+08:00", "risk_status": "verified"})
        self.original = self.snapshot()

    def snapshot(self):
        with sqlite3.connect(self.db) as connection:
            return {table: connection.execute("SELECT * FROM " + table + " ORDER BY 1,2").fetchall()
                for table in ("instruments", "bars_day", "stock_meta_asof", "trade_calendar")}

    def cache(self, day, previous=10, current=10.2):
        stamp = day + "T15:05:00+08:00"
        rows = [{"asset_type": "stock", "code": code, "exchange": exchange,
            "name": "行情名称", "current_price": current,
            "open": previous, "high": current + .1, "low": previous - .1,
            "prev_close": previous, "volume": 100, "amount": current * 10000,
            "volume_unit": "hands", "volume_raw_unit": "hands", "amount_unit": "CNY",
            "quote_source": "tencent", "quote_asof": day + "T15:00:00+08:00",
            "quote_status": "valid", "is_st": None, "delisting_risk": False}
            for code, exchange in (("600000", "SH"), ("000001", "SZ"))]
        data = {"schema_version": 1, "rows": rows, "requested": 2,
            "universe_source": "eastmoney", "fetched_at": stamp,
            "diagnostics": {"complete": True, "requested": 2, "unique": 2,
                "universe_source": "eastmoney", "started_at": stamp,
                "as_of": stamp, "fetched_at": stamp}}
        self.write_cache(day, data)
        return data

    def write_cache(self, day, data):
        (self.root / ("quotes-" + day + ".json")).write_text(json.dumps(data))

    def recover(self, as_of="2026-07-21", max_days=10):
        return recover_close_gaps(self.db, self.root, as_of, max_days, self.now)

    def test_missing_dates_recover_in_order_and_qfq_uses_previous_canonical_close(self):
        self.cache("2026-07-17")
        self.cache("2026-07-20", previous=10.2, current=10.4)
        result = self.recover()
        self.assertEqual(result["status"], "ready", result)
        self.assertEqual([r["date"] for r in result["recovered"]], ["2026-07-17", "2026-07-20"])
        self.assertEqual(result["pending"], [])
        after = self.snapshot()
        self.assertEqual(after["instruments"], self.original["instruments"])
        self.assertEqual(after["trade_calendar"], self.original["trade_calendar"])
        for old in self.original["bars_day"]:
            self.assertIn(old, after["bars_day"])
        for old in self.original["stock_meta_asof"]:
            self.assertIn(old, after["stock_meta_asof"])
        with MarketHistoryStore(self.db, readonly=True) as store:
            bars = store.connection.execute("SELECT close,is_final,source_batch FROM bars_day WHERE ts='2026-07-20'").fetchall()
            self.assertEqual([r["close"] for r in bars], [5.2, 5.2])
            self.assertTrue(all(r["is_final"] == 1 and r["source_batch"] == "official_close_snapshot:tencent" for r in bars))
            meta = store.query_stock_meta(1, as_of="2026-07-20")
            self.assertEqual(meta["risk_status"], "conflict")
            self.assertEqual(meta["risk_conflict_reason"], "previous_positive_not_cleared")
            self.assertTrue(meta["risk_conflicts"])
        self.assertEqual(self.recover()["recovered"], [])

    def test_no_gap_needs_no_cache_or_write(self):
        result = self.recover(as_of="2026-07-17")
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["recovered"], [])
        self.assertEqual(self.snapshot(), self.original)

    def test_missing_earliest_cache_does_not_bridge_with_later_quote(self):
        self.cache("2026-07-20")
        result = self.recover()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "missing_original_close_cache")
        self.assertEqual(result["pending"], ["2026-07-17", "2026-07-20"])
        self.assertEqual(self.snapshot(), self.original)

    def test_invalid_time_source_identity_or_counts_leave_database_unchanged(self):
        data = self.cache("2026-07-17")
        cases = []
        for field, value in (("fetched_at", "2026-07-20T15:05:00+08:00"),
                ("fetched_at", "2026-07-17T14:55:00+08:00"),
                ("fetched_at", "2026-07-17T15:05:00"),
                ("requested", 3), ("requested", True)):
            case = copy.deepcopy(data)
            case[field] = value
            cases.append(case)
        for field, value in (("quote_source", ""), ("quote_asof", "2026-07-16T15:00:00+08:00"),
                ("quote_asof", "2026-07-17T16:00:00+08:00"), ("code", "000001")):
            case = copy.deepcopy(data)
            case["rows"][0][field] = value
            cases.append(case)
        duplicate = copy.deepcopy(data)
        duplicate["rows"][0] = copy.deepcopy(duplicate["rows"][1])
        cases.append(duplicate)
        for field, value in (("complete", False), ("unique", 3), ("requested", 3),
                ("started_at", "2026-07-17T16:00:00+08:00")):
            case = copy.deepcopy(data)
            case["diagnostics"][field] = value
            cases.append(case)
        for number, case in enumerate(cases):
            with self.subTest(case=number):
                self.write_cache("2026-07-17", case)
                result = self.recover(as_of="2026-07-20")
                self.assertEqual(result["status"], "blocked", result)
                self.assertEqual(self.snapshot(), self.original)

    def test_original_coverage_floor_still_rejects_and_rolls_back(self):
        data = self.cache("2026-07-17")
        data["rows"][1]["volume"] = 0
        self.write_cache("2026-07-17", data)
        result = self.recover(as_of="2026-07-20")
        self.assertEqual(result["status"], "blocked", result)
        self.assertIn("original_close_gate_rejected", result["reason"])
        self.assertIn('"coverage": 0.5', result["reason"])
        self.assertEqual(self.snapshot(), self.original)

    def test_same_second_start_precision_is_preserved_in_original_gate(self):
        data = self.cache("2026-07-17")
        data["diagnostics"]["started_at"] = "2026-07-17T15:05:00.041807+08:00"
        self.write_cache("2026-07-17", data)
        result = self.recover(as_of="2026-07-20")
        self.assertEqual(result["status"], "ready", result)
        self.assertEqual(result["recovered"][0]["diagnostics"]["acquired_at"],
                         "2026-07-17T15:05:00.041807+08:00")

    def test_next_second_start_is_rejected(self):
        data = self.cache("2026-07-17")
        data["diagnostics"]["started_at"] = "2026-07-17T15:05:01+08:00"
        self.write_cache("2026-07-17", data)
        result = self.recover(as_of="2026-07-20")
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual(self.snapshot(), self.original)

    def test_unavailable_empty_quote_keeps_universe_and_is_excluded_by_original_gate(self):
        data = self.cache("2026-07-17")
        row = data["rows"][1]
        for field in ("open", "high", "low", "current_price", "prev_close", "volume", "amount",
                      "quote_source", "quote_asof"):
            row[field] = None
        row["quote_status"] = "unavailable"
        self.write_cache("2026-07-17", data)
        rows, info, _, _ = load_close_cache(self.root / "quotes-2026-07-17.json", "2026-07-17", self.now)
        self.assertEqual(len(rows), 2)
        self.assertEqual(info["requested"], 2)
        result = self.recover(as_of="2026-07-20")
        self.assertIn('"coverage": 0.5', result["reason"])
        self.assertIn('"skipped_unquoted": 1', result["reason"])
        self.assertEqual(self.snapshot(), self.original)
        # A quoted price without provenance must not use that exception.
        data["rows"][1]["current_price"] = 10.2
        self.write_cache("2026-07-17", data)
        self.assertEqual(self.recover(as_of="2026-07-20")["reason"], "missing_original_quote_source")

    def test_partial_identity_gate_uses_original_denominator_and_pending_counts(self):
        result = {"status": "partial", "reason": "identity_migration_pending",
            "coverage_numerator": 92, "coverage_denominator": 100,
            "identity_pending_rows": 8, "identity_pending_codes": list(range(8)),
            "minimum_coverage": .9, "meets_minimum_coverage": True}
        self.assertTrue(_accepted_close_result(result))
        for changed in ({"identity_pending_rows": 9, "identity_pending_codes": list(range(9))},
                {"identity_pending_codes": [1] * 8}, {"minimum_coverage": .8},
                {"coverage_numerator": 89}, {"meets_minimum_coverage": False}):
            with self.subTest(changed=changed):
                self.assertFalse(_accepted_close_result(dict(result, **changed)))

    def test_existing_nonfinal_day_is_never_flipped_to_final(self):
        with MarketHistoryStore(self.db) as store:
            store.upsert_bars("day", 1, [{"ts": "2026-07-17", "open": 5, "high": 5.1,
                "low": 4.9, "close": 5, "volume": 100, "amount": 50000,
                "adjustment": "qfq", "is_final": False}])
        before = self.snapshot()
        self.cache("2026-07-17")
        result = self.recover(as_of="2026-07-20")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "existing_nonfinal_day_requires_audited_repair")
        self.assertEqual(self.snapshot(), before)

    def test_sql_failure_rolls_back_entire_day_and_retains_completed_prior_day(self):
        self.cache("2026-07-17")
        self.cache("2026-07-20", 10.2, 10.4)
        with sqlite3.connect(self.db) as connection:
            connection.execute("CREATE TRIGGER reject_second BEFORE INSERT ON bars_day "
                "WHEN NEW.ts='2026-07-20' AND NEW.instrument_id=2 "
                "BEGIN SELECT RAISE(ABORT, 'injected_failure'); END")
        result = self.recover()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual([r["date"] for r in result["recovered"]], ["2026-07-17"])
        self.assertEqual(result["pending"], ["2026-07-20"])
        with sqlite3.connect(self.db) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM bars_day WHERE ts='2026-07-20'").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM stock_meta_asof WHERE as_of='2026-07-20'").fetchone()[0], 0)

    def test_window_limit_rejects_without_fetching_or_modifying(self):
        result = self.recover(max_days=1)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "close_gap_exceeds_bounded_window")
        self.assertEqual(self.snapshot(), self.original)

    def test_concurrent_day_write_is_retained(self):
        self.cache("2026-07-17")
        from scripts import recover_close_gaps as recovery
        original_loader = recovery.load_close_cache

        def load_after_other_writer(*args):
            with MarketHistoryStore(self.db) as store:
                store.upsert_bars("day", 1, [{"ts": "2026-07-17", "open": 5, "high": 5.1,
                    "low": 4.9, "close": 5, "volume": 100, "amount": 50000,
                    "adjustment": "qfq", "is_final": True}])
            return original_loader(*args)

        with patch.object(recovery, "load_close_cache", load_after_other_writer):
            result = self.recover(as_of="2026-07-20")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "target_day_changed_or_already_exists")
        with sqlite3.connect(self.db) as connection:
            self.assertEqual(connection.execute("SELECT close FROM bars_day WHERE ts='2026-07-17'").fetchall(), [(5.0,)])

    def test_failed_ingestion_cannot_add_instruments_or_metadata(self):
        data = self.cache("2026-07-17")
        data["rows"][1]["code"] = "000002"
        self.write_cache("2026-07-17", data)
        result = self.recover(as_of="2026-07-20")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(self.snapshot(), self.original)


if __name__ == "__main__":
    unittest.main()
