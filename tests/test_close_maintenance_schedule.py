from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

from scripts.close_maintenance_run import CN, maintenance_window, run_maintenance, run_finite
from scripts.prepare_close_maintenance_launchd import LABEL, checked_runner, prepare_agent

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 22, 14, 10, tzinfo=CN)


class MaintenanceScheduleTests(unittest.TestCase):
    def test_calendar_start_window_and_late_wake_skip_before_repair(self):
        runner,notifier=Mock(),Mock()
        for now in (NOW.replace(hour=14,minute=9),NOW.replace(minute=15),NOW.replace(minute=40),
                    NOW.replace(day=20),NOW.replace(month=10,day=1)):
            with self.subTest(now=now):
                result,code=run_maintenance('/missing.sqlite',now=now,command_runner=runner,notifier=notifier)
                self.assertEqual(code,0)
                self.assertTrue(result['status'].startswith('skipped_'))
        runner.assert_not_called()
        notifier.assert_not_called()

    def test_finite_maintenance_uses_same_program_real_day_and_absolute_cutoff(self):
        runner=Mock(return_value=0)
        result,code=run_maintenance('/market.sqlite',now=NOW,command_runner=runner)
        self.assertEqual(code,0)
        self.assertFalse(result['report_generated'])
        command,seconds=runner.call_args.args
        self.assertEqual(command[:2],['/usr/bin/python3',str(ROOT/'scripts/recover_close_gaps.py')])
        self.assertEqual(command[command.index('--date')+1],'2026-12-22')
        self.assertIn('--maintenance',command)
        self.assertEqual(command[command.index('--deadline')+1],'2026-12-22T14:40:00+08:00')
        self.assertLessEqual(seconds,1200)
        self.assertIn('--max-requests',command)

    def test_failure_notifies_locally_and_preserves_exit_status(self):
        notifier=Mock()
        result,code=run_maintenance('/market.sqlite',now=NOW,command_runner=Mock(return_value=2),notifier=notifier)
        self.assertEqual(code,2)
        self.assertEqual(result['status'],'maintenance_failed')
        notifier.assert_called_once_with('2026-12-22','maintenance',2)

    def test_outer_timeout_is_failure_with_local_notification(self):
        notifier=Mock()
        _,code=run_maintenance('/market.sqlite',now=NOW,command_runner=Mock(return_value=124),notifier=notifier)
        self.assertEqual(code,124)
        notifier.assert_called_once_with('2026-12-22','maintenance',124)

    def test_hard_timeout_reaps_its_owned_process_group(self):
        with tempfile.TemporaryDirectory() as directory:
            marker=Path(directory)/'pid'
            code=run_finite([sys.executable,'-c',
                'import os,time,pathlib;pathlib.Path('+repr(str(marker))+').write_text(str(os.getpid()));time.sleep(30)'],.2)
            self.assertEqual(code,124)
            pid=int(marker.read_text())
            with self.assertRaises(ProcessLookupError): os.kill(pid,0)


class MaintenanceInstallerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        (self.root/'launchd').mkdir()
        shutil.copy2(ROOT/'launchd'/(LABEL+'.plist'),self.root/'launchd'/(LABEL+'.plist'))
        self.db=self.root/'market.sqlite'
        self.db.write_bytes(b'')
        self.runner=self.root/'existing-query-runner.sh'
        self.runner.write_text('#!/bin/zsh\nexit 0\n')
        self.runner.chmod(0o700)

    def test_new_label_only_finite_weekdays_no_immediate_run_no_secret_environment(self):
        result=prepare_agent(self.root,self.db,self.runner,host_timezone='Asia/Shanghai')
        self.assertEqual(result['Label'],LABEL)
        self.assertFalse(result['RunAtLoad'])
        self.assertNotIn('KeepAlive',result)
        self.assertNotIn('StartInterval',result)
        self.assertEqual({(v['Weekday'],v['Hour'],v['Minute']) for v in result['StartCalendarInterval']},
                         {(day,14,10) for day in range(1,6)})
        self.assertEqual(set(result['EnvironmentVariables']),
                         {'PATH','TZ','CHANLUN_MARKET_HISTORY_DB_PATH','CHANLUN_IWENCAI_RUNNER'})
        self.assertEqual(result['EnvironmentVariables']['CHANLUN_IWENCAI_RUNNER'],str(self.runner))

    def test_unsafe_runner_symlink_wrong_timezone_and_mutated_schedule_rejected(self):
        self.runner.chmod(0o777)
        with self.assertRaises(ValueError): checked_runner(self.runner)
        self.runner.chmod(0o700)
        alias=self.root/'alias.sh';alias.symlink_to(self.runner)
        with self.assertRaises(ValueError): checked_runner(alias)
        with self.assertRaises(ValueError): prepare_agent(self.root,self.db,self.runner,host_timezone='UTC')
        template=self.root/'launchd'/(LABEL+'.plist')
        data=plistlib.loads(template.read_bytes());data['RunAtLoad']=True
        template.write_bytes(plistlib.dumps(data))
        with self.assertRaises(ValueError): prepare_agent(self.root,self.db,self.runner,host_timezone='Asia/Shanghai')


if __name__=='__main__':
    unittest.main()
