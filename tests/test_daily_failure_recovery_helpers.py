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
from scripts.harvest_close_quotes import HarvestDeadline, acquisition_deadline, harvest_close_quotes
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
