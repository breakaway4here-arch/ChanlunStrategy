#!/usr/bin/env python3
"""Render one finite 14:10 LaunchAgent using an existing private query runner."""

import argparse
import os
from pathlib import Path
import plistlib
import stat

LABEL = "com.breakaway4here.chanlun-close-maintenance"
ROOT = Path(__file__).resolve().parents[1]


def checked_runner(value):
    runner = Path(value).expanduser()
    if not runner.is_absolute() or runner.is_symlink():
        raise ValueError("query runner must be an absolute regular file")
    details = runner.stat()
    if (not stat.S_ISREG(details.st_mode) or details.st_uid not in (0, os.getuid())
            or details.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        raise ValueError("query runner owner or permissions are unsafe")
    return runner


def prepare_agent(root, market_db, runner, *, host_timezone):
    root, market_db = Path(root), Path(market_db)
    if host_timezone != "Asia/Shanghai":
        raise ValueError("launchd host timezone must be Asia/Shanghai")
    if not root.is_absolute() or not market_db.is_absolute() or not market_db.is_file():
        raise ValueError("absolute release and existing database paths are required")
    runner = checked_runner(runner)
    with (root / "launchd" / (LABEL + ".plist")).open("rb") as handle:
        value = plistlib.load(handle)
    expected = {(weekday, 14, 10) for weekday in range(1, 6)}
    rows = value.get("StartCalendarInterval", [])
    if (value.get("Label") != LABEL or value.get("RunAtLoad") is not False
            or value.get("KeepAlive", False) or "StartInterval" in value
            or len(rows) != 5 or any(set(row) != {"Weekday", "Hour", "Minute"} for row in rows)
            or {(row.get("Weekday"), row.get("Hour"), row.get("Minute")) for row in rows} != expected):
        raise ValueError("invalid finite maintenance scheduler template")
    value["WorkingDirectory"] = str(root)
    value["ProgramArguments"] = ["/bin/zsh", str(root / "scripts/close_maintenance_run.sh")]
    value["EnvironmentVariables"] = {
        "PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", "TZ": "Asia/Shanghai",
        "CHANLUN_MARKET_HISTORY_DB_PATH": str(market_db), "CHANLUN_IWENCAI_RUNNER": str(runner),
    }
    logs = root / ".cache/chanlun/close-maintenance/logs"
    value["StandardOutPath"] = str(logs / "launchd.stdout.log")
    value["StandardErrorPath"] = str(logs / "launchd.stderr.log")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--iwencai-runner", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        zone = "/".join(Path("/etc/localtime").resolve().parts[-2:])
        candidate = prepare_agent(args.root, args.db, args.iwencai_runner, host_timezone=zone)
        descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(plistlib.dumps(candidate, sort_keys=False))
        print("Finite 14:10 maintenance LaunchAgent candidate prepared")
        return 0
    except (OSError, ValueError, TypeError, plistlib.InvalidFileException):
        print("Cannot prepare maintenance LaunchAgent. Check paths, owner, mode and host timezone.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
