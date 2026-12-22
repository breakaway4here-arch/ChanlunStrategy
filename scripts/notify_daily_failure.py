#!/usr/bin/env python3
"""Send one local macOS notification per failed daily task stage and date."""

import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import json
from pathlib import Path
import subprocess

ROOT_DIR = Path(__file__).resolve().parents[1]
CN = timezone(timedelta(hours=8))
STAGES = {
    "preflight": "发布来源检查",
    "remote_sync": "远端同步",
    "existing_report": "已有日报检查",
    "close_history": "历史行情恢复",
    "maintenance": "14:10历史行情维护",
    "generation": "日报生成",
    "report_validation": "日报校验",
    "publication": "日报发布",
}
APPLESCRIPT = '''on run argv
    display notification (item 1 of argv) with title "缠论日报任务失败"
end run'''


def notify_failure(trade_date, stage, exit_code, state_dir, *, runner=subprocess.run):
    parsed = datetime.strptime(trade_date, "%Y-%m-%d").date()
    if parsed.isoformat() != trade_date or stage not in STAGES or exit_code <= 0:
        raise ValueError("invalid task failure notification")
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    receipt = state_dir / (trade_date + "-" + stage + ".json")
    lock = receipt.with_suffix(".lock")
    with lock.open("a") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        if receipt.is_file():
            try:
                old = json.loads(receipt.read_text(encoding="utf-8"))
                if old.get("status") == "local_notification_sent":
                    return {"status": "already_notified", "trade_date": trade_date, "stage": stage}
            except (OSError, ValueError):
                pass
        log_name = "close-maintenance/logs/run.log" if stage == "maintenance" else "daily_run.log"
        message = "{} {}未完成，请查看 {}。".format(trade_date, STAGES[stage], log_name)
        result = runner(["/usr/bin/osascript", "-e", APPLESCRIPT, message],
                        capture_output=True, timeout=5, check=False)
        payload = {"status": "local_notification_sent" if result.returncode == 0 else "local_notification_failed",
                   "trade_date": trade_date, "stage": stage, "exit_code": exit_code,
                   "attempted_at": datetime.now(CN).isoformat()}
        # The receipt is private operational state and never a public report.
        receipt.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
        return payload


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True)
    parser.add_argument("--stage", choices=sorted(STAGES), required=True)
    parser.add_argument("--exit-code", type=int, required=True)
    parser.add_argument("--state-dir", default=str(ROOT_DIR / ".cache/chanlun/task-alerts"))
    args = parser.parse_args(argv)
    try:
        result = notify_failure(args.date, args.stage, args.exit_code, args.state_dir)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result = {"status": "local_notification_failed", "error_type": type(exc).__name__}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in ("already_notified", "local_notification_sent") else 1


if __name__ == "__main__":
    raise SystemExit(main())
