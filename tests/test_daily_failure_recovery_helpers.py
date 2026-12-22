import hashlib
import json
from pathlib import Path
import signal
import sqlite3
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from chanlun import quote_sources
from scripts.harvest_close_quotes import (HarvestDeadline, acquisition_deadline, harvest_close_quotes,
                                         same_day_inventory, fetch_cached_inventory_quotes)
from tests.test_quote_sources import Session, sina
from scripts.notify_daily_failure import notify_failure


NOW = datetime(2026, 12, 21, 15, 20, tzinfo=timezone(timedelta(hours=8)))


class CloseQuoteHarvestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "market.sqlite"
        with sqlite3.connect(self.db) as connection:
            connection.execute("CREATE TABLE sentinel(value TEXT)")
            connection.execute("INSERT INTO sentinel VALUES ('unchanged')")
        self.before = hashlib.sha256(self.db.read_bytes()).hexdigest()

    def fetcher(self, **kwargs):
        row = dict(asset_type="stock", exchange="SH", code="600000", name="测试",
                   open=10.0, high=10.3, low=9.9, current_price=10.2, prev_close=10.0,
                   volume=100, amount=102000, volume_unit="hands", amount_unit="CNY",
                   quote_source="eastmoney", quote_asof="2026-12-21T15:00:00+08:00")
        rows = [row]
        return quote_sources.fetch_quotes(
            lambda **kw: (rows, dict(complete=True, requested=1, unique=1)),
            session=Mock(get=Mock(side_effect=AssertionError("unexpected network"))),
            now=NOW, db_path=kwargs["db_path"], cache_dir=kwargs["cache_dir"],
        )

    def test_same_day_close_uses_real_cache_writer_and_never_changes_database(self):
        result = harvest_close_quotes(self.db, self.root / "quotes", "2026-12-21",
                                      now=NOW, fetcher=self.fetcher)
        self.assertEqual(result["status"], "cache_saved")
        self.assertEqual(result["valid_quotes"], 1)
        cached = json.loads(Path(result["cache_path"]).read_text())
        self.assertEqual(cached["rows"][0]["current_price"], 10.2)
        self.assertEqual(cached["rows"][0]["quote_asof"], "2026-12-21T15:00:00+08:00")
        self.assertEqual(self.before, hashlib.sha256(self.db.read_bytes()).hexdigest())
        self.assertFalse(result["formal_db_written"])
        self.assertFalse(result["report_generated"])

    def test_historical_future_intraday_and_weekend_do_not_request_or_write(self):
        never = Mock(side_effect=AssertionError("must not fetch"))
        cases = [("2026-12-18", NOW), ("2026-12-22", NOW),
                 ("2026-12-21", NOW.replace(hour=14)),
                 ("2026-12-20", NOW.replace(day=20))]
        for day, now in cases:
            with self.subTest(day=day, now=now):
                result = harvest_close_quotes(self.db, self.root / "quotes", day,
                                              now=now, fetcher=never)
                self.assertEqual(result["status"], "blocked_date_or_session")
        never.assert_not_called()
        self.assertFalse((self.root / "quotes").exists())

    def test_provider_failure_does_not_claim_saved_cache(self):
        result = harvest_close_quotes(self.db, self.root / "quotes", "2026-12-21", now=NOW,
                                      fetcher=lambda **kw: ([], {"complete": False}))
        self.assertEqual(result["status"], "cache_unavailable")
        self.assertEqual(self.before, hashlib.sha256(self.db.read_bytes()).hexdigest())

    def test_empty_result_preserves_existing_close_cache(self):
        good = harvest_close_quotes(self.db, self.root / "quotes", "2026-12-21", now=NOW,
                                    fetcher=self.fetcher)
        target = Path(good["cache_path"])
        old = target.read_bytes()

        def empty(**kwargs):
            candidate = Path(kwargs["cache_dir"]) / target.name
            diagnostic = dict(complete=True, requested=0, unique=0, valid_quotes=0,
                              fetched_at=NOW.isoformat())
            candidate.write_text(json.dumps(dict(schema_version=1, rows=[], requested=0,
                                                 fetched_at=NOW.isoformat(), diagnostics=diagnostic)))
            return [], diagnostic

        result = harvest_close_quotes(self.db, target.parent, "2026-12-21", now=NOW,
                                      fetcher=empty)
        self.assertEqual(result["status"], "cache_unavailable")
        self.assertEqual(target.read_bytes(), old)

    def test_silent_writer_failure_does_not_use_old_file_as_new_success(self):
        good = harvest_close_quotes(self.db, self.root / "quotes", "2026-12-21", now=NOW,
                                    fetcher=self.fetcher)
        target = Path(good["cache_path"])
        old = target.read_bytes()

        def no_write(**kwargs):
            cached = json.loads((Path(kwargs["cache_dir"]) / target.name).read_text())
            diagnostic = dict(cached["diagnostics"], fetched_at=NOW.replace(minute=21).isoformat())
            return cached["rows"], diagnostic

        result = harvest_close_quotes(self.db, target.parent, "2026-12-21", now=NOW,
                                      fetcher=no_write)
        self.assertEqual(result["status"], "cache_unavailable")
        self.assertEqual(target.read_bytes(), old)

    def test_changed_original_is_preserved_instead_of_overwritten(self):
        cache_dir = self.root / "quotes"
        target = cache_dir / "quotes-2026-12-21.json"

        def concurrent(**kwargs):
            result = self.fetcher(**kwargs)
            target.write_text("newer concurrent cache")
            return result

        result = harvest_close_quotes(self.db, cache_dir, "2026-12-21", now=NOW,
                                      fetcher=concurrent)
        self.assertEqual(result["status"], "cache_changed_during_collection")
        self.assertEqual(target.read_text(), "newer concurrent cache")

    def test_acquisition_deadline_escapes_provider_exception_handler_and_clears_timer(self):
        previous = signal.getsignal(signal.SIGALRM)
        with self.assertRaises(HarvestDeadline):
            with acquisition_deadline(.01):
                try:
                    time.sleep(.05)
                except Exception:
                    self.fail("provider swallowed the acquisition deadline")
        self.assertEqual(signal.getsignal(signal.SIGALRM), previous)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL)[0], 0)

    def old_inventory(self, source="eastmoney"):
        self.fetcher(db_path=self.db, cache_dir=self.root)
        original=json.loads((self.root/"quotes-2026-12-21.json").read_text())
        second=dict(original["rows"][0], exchange="SZ", code="000001", is_st=True)
        original["rows"].append(second)
        old_time="2026-12-21T14:47:25+08:00"
        original.update(requested=2, universe_source=source, fetched_at=old_time)
        original["diagnostics"].update(requested=2, unique=2, fetched=2, universe_source=source,
                                       fetched_at=old_time, as_of=old_time, started_at=old_time)
        for row in original["rows"]:
            row["quote_asof"]=old_time
        raw=json.dumps(original).encode()
        (self.root/"quotes-2026-12-21.json").write_bytes(raw)
        return raw

    def test_identity_fallback_clears_old_prices_preserves_risk_and_records_source(self):
        raw=self.old_inventory("sina_hs_a")
        identities,proof=same_day_inventory(raw,"2026-12-21",NOW)
        self.assertEqual(len(identities),2)
        self.assertTrue(identities[1]["is_st"])
        self.assertNotIn("current_price",identities[0])
        self.assertNotIn("quote_asof",identities[0])
        def fallback(rows, evidence, **kwargs):
            return fetch_cached_inventory_quotes(rows,evidence,session=Session(
                sina(date="2026-12-21")+sina("sz000001",date="2026-12-21")),**kwargs)
        result=harvest_close_quotes(self.db,self.root,"2026-12-21",now=NOW,
            fetcher=lambda **kw:([],{"complete":False}),fallback_fetcher=fallback)
        self.assertEqual(result["status"],"cache_saved")
        cached=json.loads(Path(result["cache_path"]).read_text())
        self.assertEqual(cached["universe_source"],"sina_hs_a")
        self.assertEqual(cached["diagnostics"]["universe_source"],"sina_hs_a")
        self.assertEqual(cached["diagnostics"]["attempts"][0]["source"],"cached_universe")
        self.assertEqual(cached["inventory_reuse"],proof)
        self.assertEqual({r["quote_source"] for r in cached["rows"]},{"sina"})
        self.assertEqual({r["quote_asof"] for r in cached["rows"]},{"2026-12-21T15:00:00+08:00"})

    def test_low_coverage_fallback_keeps_denominator_and_canonical_cache_for_retry(self):
        raw=self.old_inventory()
        def fallback(rows, evidence, **kwargs):
            return fetch_cached_inventory_quotes(rows,evidence,session=Session(sina(date="2026-12-21")),**kwargs)
        result=harvest_close_quotes(self.db,self.root,"2026-12-21",now=NOW,
            fetcher=lambda **kw:([],{"complete":False}),fallback_fetcher=fallback)
        self.assertEqual(result["status"],"partial_cache_saved")
        self.assertEqual(result["requested"],2)
        self.assertEqual(result["valid_quotes"],1)
        self.assertEqual((self.root/"quotes-2026-12-21.json").read_bytes(),raw)
        partial=json.loads(Path(result["cache_path"]).read_text())
        missing=next(r for r in partial["rows"] if r["code"]=="000001")
        self.assertIsNone(missing["current_price"])
        self.assertTrue(missing["is_st"])

    def test_failed_fallback_cannot_promote_or_reuse_stale_prices(self):
        raw=self.old_inventory()
        def fallback(rows, evidence, **kwargs):
            return fetch_cached_inventory_quotes(rows,evidence,session=Session(),**kwargs)
        result=harvest_close_quotes(self.db,self.root,"2026-12-21",now=NOW,
            fetcher=lambda **kw:([],{"complete":False}),fallback_fetcher=fallback)
        self.assertEqual(result["status"],"cache_unavailable")
        self.assertEqual((self.root/"quotes-2026-12-21.json").read_bytes(),raw)

    def test_fallback_above_threshold_still_cannot_drop_a_previously_valid_close(self):
        row=dict(asset_type="stock",exchange="SH",name="测试",open=10.,high=10.3,low=9.9,
                 current_price=10.2,prev_close=10.,volume=100,amount=102000,volume_unit="hands",
                 amount_unit="CNY",quote_source="eastmoney",quote_asof="2026-12-21T15:00:00+08:00")
        originals=[dict(row,code=str(600000+i)) for i in range(11)]
        quote_sources.fetch_quotes(lambda **kw:(originals,dict(complete=True,requested=11,unique=11)),
            session=Mock(get=Mock(side_effect=AssertionError("network"))),now=NOW,cache_dir=self.root)
        target=self.root/"quotes-2026-12-21.json"
        raw=target.read_bytes()
        text="".join(sina("sh"+str(600000+i),date="2026-12-21") for i in range(10))
        def fallback(rows,evidence,**kwargs):
            return fetch_cached_inventory_quotes(rows,evidence,session=Session(text),**kwargs)
        result=harvest_close_quotes(self.db,self.root,"2026-12-21",now=NOW,
            fetcher=lambda **kw:([],{"complete":False}),fallback_fetcher=fallback)
        self.assertEqual(result["status"],"existing_cache_preserved")
        self.assertEqual(result["valid_quotes"],10)
        self.assertEqual(result["previous_valid_quotes"],11)
        self.assertEqual(target.read_bytes(),raw)

    def test_inventory_rejects_wrong_day_incomplete_duplicate_and_future(self):
        raw=self.old_inventory()
        for kind in ("wrong_day","incomplete","duplicate","future"):
            bad=json.loads(raw)
            if kind=="wrong_day": bad["fetched_at"]="2026-12-18T15:00:00+08:00"
            if kind=="future": bad["fetched_at"]="2026-12-21T15:21:00+08:00"
            if kind=="incomplete": bad["diagnostics"]["complete"]=False
            if kind=="duplicate": bad["rows"][1]=dict(bad["rows"][0])
            with self.subTest(kind=kind),self.assertRaises(ValueError):
                same_day_inventory(json.dumps(bad).encode(),"2026-12-21",NOW)

    def test_nested_deadline_preserves_shorter_outer_budget(self):
        started=time.monotonic()
        with self.assertRaises(HarvestDeadline):
            with acquisition_deadline(.02):
                with acquisition_deadline(1):
                    time.sleep(.1)
        self.assertLess(time.monotonic()-started,.09)


class LocalFailureNotificationTests(unittest.TestCase):
    def test_local_notification_deduplicates_by_day_and_stage(self):
        with tempfile.TemporaryDirectory() as directory:
            runner = Mock(return_value=subprocess.CompletedProcess([], 0))
            first = notify_failure("2026-12-21", "generation", 9, directory, runner=runner)
            second = notify_failure("2026-12-21", "generation", 9, directory, runner=runner)
            notify_failure("2026-12-21", "remote_sync", 1, directory, runner=runner)
            self.assertEqual(first["status"], "local_notification_sent")
            self.assertEqual(second["status"], "already_notified")
            self.assertEqual(runner.call_count, 2)
            command = runner.call_args.args[0]
            self.assertEqual(command[0], "/usr/bin/osascript")
            self.assertNotIn("2026-12-21", command[2])
            self.assertIn("2026-12-21", command[3])

    def test_failed_native_notification_can_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            runner = Mock(side_effect=[subprocess.CompletedProcess([], 1),
                                       subprocess.CompletedProcess([], 0)])
            self.assertEqual(notify_failure("2026-12-21", "generation", 9, directory,
                                            runner=runner)["status"], "local_notification_failed")
            self.assertEqual(notify_failure("2026-12-21", "generation", 9, directory,
                                            runner=runner)["status"], "local_notification_sent")
            self.assertEqual(runner.call_count, 2)


if __name__ == "__main__":
    unittest.main()
