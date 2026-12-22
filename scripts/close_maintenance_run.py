#!/usr/bin/env python3
"""Run one 14:10 history-maintenance opportunity before the read-only preclose."""

import argparse
from datetime import datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CN = timezone(timedelta(hours=8))


def maintenance_window(now, db_path):
    from chanlun.preclose_schedule import is_trading_day

    if now.utcoffset() is None:
        raise ValueError("timezone-aware actual clock required")
    now = now.astimezone(CN)
    day = now.date().isoformat()
    if not is_trading_day(day, db_path):
        return {"status": "skipped_nontrading_day", "trade_date": day}
    if not time(14, 10) <= now.time().replace(tzinfo=None) < time(14, 15):
        return {"status": "skipped_outside_start_window", "trade_date": day}
    cutoff = now.replace(hour=14, minute=40, second=0, microsecond=0)
    return {"status": "eligible", "trade_date": day, "deadline": cutoff}


def stop_process_group(process):
    # The repair adapter inherits this group, including its finite CLI requests.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def run_finite(command, timeout):
    process = subprocess.Popen(command, start_new_session=True)
    previous_handler = signal.getsignal(signal.SIGTERM)

    def interrupted(_signum, _frame):
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, interrupted)
    try:
        try:
            result = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return 124
        return result
    finally:
        # Also clean helpers left after a successful/rejected repair command.
        stop_process_group(process)
        signal.signal(signal.SIGTERM, previous_handler)


def run_maintenance(db_path, *, now=None, max_seconds=1200, max_requests=120,
                    command_runner=run_finite, notifier=None):
    current = now or datetime.now(CN)
    decision = maintenance_window(current, db_path)
    if decision["status"] != "eligible":
        return decision, 0
    if not 0 < max_seconds <= 1740 or not 0 < max_requests <= 120:
        raise ValueError("invalid finite maintenance budget")
    deadline = decision["deadline"]
    # Reserve time for process-group cleanup before the absolute 14:40 limit.
    seconds = min(float(max_seconds), (deadline - current).total_seconds() - 5)
    if seconds <= 0:
        return {"status": "skipped_outside_start_window", "trade_date": decision["trade_date"]}, 0
    command = ["/usr/bin/python3", str(ROOT / "scripts/recover_close_gaps.py"),
               "--date", decision["trade_date"], "--db", str(db_path), "--maintenance",
               "--deadline", deadline.isoformat(), "--max-seconds", str(seconds),
               "--max-requests", str(max_requests)]
    try:
        code = command_runner(command, seconds)
    except (OSError, subprocess.SubprocessError):
        code = 1
    if code != 0:
        if notifier is None:
            from scripts.notify_daily_failure import notify_failure
            notifier = lambda day, stage, exit_code: notify_failure(
                day, stage, exit_code, ROOT / ".cache/chanlun/task-alerts")
        try:
            notifier(decision["trade_date"], "maintenance", abs(code))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return {"status": "ready" if code == 0 else "maintenance_failed",
            "trade_date": decision["trade_date"], "exit_code": code,
            "deadline": deadline.isoformat(), "report_generated": False}, code


def main(argv=None):
    from config import MARKET_HISTORY_DB_PATH
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=MARKET_HISTORY_DB_PATH)
    parser.add_argument("--max-seconds", type=float, default=1200)
    parser.add_argument("--max-requests", type=int, default=120)
    args = parser.parse_args(argv)
    result, code = run_maintenance(args.db, max_seconds=args.max_seconds, max_requests=args.max_requests)
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
