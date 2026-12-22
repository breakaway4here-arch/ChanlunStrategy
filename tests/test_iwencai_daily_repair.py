import copy
import hashlib
import json
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from chanlun.iwencai_daily_repair import (CN, RepairUnavailable, _request,
    fetch_daily_repair, queries, resolve_runner)
from chanlun.market_history_store import MarketHistoryStore


class IwencaiDailyRepairTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.db = self.root / 'market.sqlite'
        self.cache = self.root / 'cache'
        self.now = datetime(2026, 12, 22, 14, 10, tzinfo=CN)
        self.day = '2026-12-11'
        self.days = ['2026-12-07','2026-12-08','2026-12-09','2026-12-10']
        with MarketHistoryStore(self.db) as store:
            self.instrument = store.upsert_instrument('stock','SH','600000')
            store.upsert_bars('day', self.instrument, [dict(ts=day, open=10,
                high=10.2,low=9.8,close=10,volume=100,amount=50000,
                adjustment='qfq',is_final=True,volume_unit='hands',
                volume_raw_unit='shares',volume_source='sina',amount_unit='CNY',
                amount_source='sina',amount_available=True) for day in self.days])
        self.calls = []
        self.rows = [self.source('600000.SH')]

    def source(self, identity):
        row = {'股票代码':identity}
        for day in self.days + [self.day]:
            suffix='['+day.replace('-','')+']'
            prices=[5,5.1,4.9,5] if day!=self.day else [5,5.3,4.9,5.2]
            for field,value in zip(('开盘价','最高价','最低价','收盘价'),prices):
                row[field+'_前复权'+suffix]=value
            row['成交量'+suffix]=10000
            row['成交额'+suffix]=50000 if day!=self.day else 52000
            row['收盘价_不复权'+suffix]=prices[-1]
        return row

    def provider(self, query, page, limit, timeout):
        self.calls.append((query,page,limit,timeout))
        rows=self.rows[(page-1)*limit:page*limit]
        return {'success':True,'query':query,'code_count':len(self.rows),
            'page':str(page),'limit':str(limit),'returned_count':len(rows),
            'has_more':page*limit<len(self.rows),'datas':copy.deepcopy(rows)}

    def fetch(self, **kwargs):
        options=dict(cache_dir=self.cache,now=self.now,max_requests=24,
                     fetcher=self.provider)
        options.update(kwargs)
        return fetch_daily_repair(self.db,self.day,**options)

    def test_alignment_quantity_and_readonly_database(self):
        before=hashlib.sha256(self.db.read_bytes()).hexdigest()
        result=self.fetch()
        self.assertEqual(result['diagnostics']['status'],'verified',result)
        self.assertTrue(result['diagnostics']['pages_complete'])
        self.assertEqual(result['diagnostics']['requests'],2)
        row=result['bars'][0]
        self.assertEqual((row['open'],row['high'],row['low'],row['close']),
                         (10,10.6,9.8,10.4))
        self.assertEqual((row['volume'],row['amount']),(100,52000))
        self.assertIsNone(row['expected_old'])
        self.assertEqual(row['identity_key'],'stock|SH|600000')
        self.assertEqual(len(row['anchors']),4)
        self.assertEqual(row['source_batch'],'ongoing:iwencai_verified')
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(),before)

    def test_existing_final_never_requests_or_proposes_replacement(self):
        with MarketHistoryStore(self.db) as store:
            store.upsert_bars('day',self.instrument,[dict(ts=self.day,open=1,
                high=1,low=1,close=1,volume=1,amount=100,adjustment='qfq',is_final=True)])
        result=self.fetch()
        self.assertEqual(result['bars'],[])
        self.assertEqual(result['diagnostics']['skipped_final'],1)
        self.assertEqual(self.calls,[])

    def test_nonfinal_proposal_carries_exact_expected_old(self):
        with MarketHistoryStore(self.db) as store:
            store.upsert_bars('day',self.instrument,[dict(ts=self.day,open=1,
                high=1,low=1,close=1,volume=1,amount=100,adjustment='qfq',is_final=False)])
        row=self.fetch()['bars'][0]
        self.assertEqual(row['expected_old']['is_final'],0)
        self.assertEqual(row['expected_old']['close'],1)

    def test_budget_resumes_existing_pages_without_repeating_calls(self):
        first=self.fetch(max_requests=1)
        self.assertEqual(first['diagnostics']['reason'],'request_budget_exhausted')
        self.assertEqual(len(self.calls),1)
        second=self.fetch(max_requests=1)
        self.assertEqual(second['diagnostics']['status'],'verified',second)
        self.assertEqual(second['diagnostics']['requests'],1)
        self.assertEqual(len(self.calls),2)
        self.assertNotEqual(self.calls[0][0],self.calls[1][0])

    def test_day_change_discards_partial_cohort_and_keeps_evidence(self):
        self.fetch(max_requests=1)
        self.now+=timedelta(days=1)
        result=self.fetch(max_requests=1)
        self.assertEqual(result['diagnostics']['reason'],'request_budget_exhausted')
        self.assertEqual(len(self.calls),2)
        self.assertEqual(self.calls[0][0],self.calls[1][0])
        self.assertTrue(list(self.cache.rglob('*.invalid-*')))

    def test_changed_total_discards_group_then_recovers_after_cooldown(self):
        self.rows=[self.source('60{:04}'.format(i)+'.SH') for i in range(501)]
        first=self.fetch(max_requests=1)
        self.assertEqual(first['diagnostics']['reason'],'request_budget_exhausted')
        self.rows=self.rows[:500]
        second=self.fetch(max_requests=24)
        self.assertEqual(second['diagnostics']['reason'],'pagination_mismatch')
        self.assertTrue(list(self.cache.rglob('*.invalid-*')))
        self.assertFalse(list(self.cache.rglob('[0-9][0-9].json')))
        self.now+=timedelta(seconds=301)
        third=self.fetch(max_requests=24)
        self.assertEqual(third['diagnostics']['status'],'verified',third)

    def test_cross_page_duplicate_discards_entire_group_and_recovers(self):
        self.rows=[self.source('60{:04}'.format(i)+'.SH') for i in range(501)]
        self.rows[-1]=self.rows[0]
        first=self.fetch()
        self.assertEqual(first['diagnostics']['reason'],'duplicate_identity_across_pages')
        self.assertFalse(list(self.cache.rglob('[0-9][0-9].json')))
        count=len(self.calls)
        second=self.fetch()
        self.assertEqual(second['diagnostics']['reason'],'provider_cooldown')
        self.assertEqual(len(self.calls),count)
        self.rows[-1]=self.source('600500.SH')
        self.now+=timedelta(seconds=301)
        self.assertEqual(self.fetch()['diagnostics']['status'],'verified')

    def test_unsafe_identity_never_yields_rows(self):
        self.rows[0]['股票代码']='000001.SH'
        result=self.fetch()
        self.assertEqual(result['bars'],[])
        self.assertEqual(result['diagnostics']['reason'],'invalid_or_duplicate_identity')

    def test_corrupt_cached_page_is_replaced_without_trusting_its_hash(self):
        self.fetch(max_requests=1)
        page=next(self.cache.rglob('01.json'))
        saved=json.loads(page.read_bytes());saved['response']['datas'][0]['成交量[20261211]']=1
        page.write_text(json.dumps(saved))
        result=self.fetch()
        self.assertEqual(result['diagnostics']['status'],'verified',result)
        self.assertEqual(result['bars'][0]['volume'],100)
        self.assertTrue(list(self.cache.rglob('*.invalid-*')))

    def test_bad_anchor_stays_pending(self):
        self.rows[0]['最高价_前复权[20261208]']=100
        result=self.fetch()
        self.assertTrue(result['diagnostics']['pages_complete'])
        self.assertEqual(result['bars'],[])
        self.assertEqual(result['diagnostics']['pending']['stock|SH|600000'],'anchor_price_conflict')

    def test_wrong_query_and_wrong_date_fields_are_not_accepted(self):
        def wrong_query(query,page,limit,timeout):
            body=self.provider(query,page,limit,timeout)
            body['query']='今天行情'
            return body
        result=self.fetch(fetcher=wrong_query)
        self.assertEqual(result['diagnostics']['reason'],'query_mismatch')
        self.assertEqual(result['bars'],[])
        self.now+=timedelta(seconds=301)
        for field in ('开盘价','最高价','最低价','收盘价'):
            self.rows[0].pop(field+'_前复权[20261211]')
        result=self.fetch()
        self.assertEqual(result['bars'],[])
        self.assertIn('field_missing_or_conflict',next(iter(result['diagnostics']['pending'].values())))

    def test_sqlite_failure_is_reported_without_dispatch(self):
        result=fetch_daily_repair(self.root, self.day, cache_dir=self.cache,
            now=self.now,fetcher=self.provider)
        self.assertEqual(result['bars'],[])
        self.assertEqual(result['diagnostics']['reason'],'source_or_snapshot_unavailable')
        self.assertEqual(self.calls,[])

    def test_current_quantity_conflict_isolated_from_validated_price_rows(self):
        def conflict(query,page,limit,timeout):
            body=self.provider(query,page,limit,timeout)
            if '每日前复权' not in query:
                body['datas'][0]['成交额[20261211]']=1
            return body
        result=self.fetch(fetcher=conflict)
        self.assertEqual(result['bars'],[])
        self.assertEqual(result['diagnostics']['pending']['stock|SH|600000'],
                         'target_quantity_sources_conflict')

    def test_provider_failure_is_cooled_down_without_retaining_error_secrets(self):
        def fail(*_args):raise RuntimeError('SECRET_MUST_NOT_BE_SAVED')
        first=self.fetch(fetcher=fail)
        self.assertEqual(first['diagnostics']['requests'],1)
        second=self.fetch(fetcher=fail)
        self.assertEqual(second['diagnostics']['requests'],0)
        self.assertEqual(second['diagnostics']['reason'],'provider_cooldown')
        self.assertNotIn('SECRET',next(self.cache.rglob('failure.json')).read_text())

    def test_invalid_cooldown_marker_does_not_permanently_block_recovery(self):
        def fail(*_args):raise RuntimeError('failure')
        self.fetch(fetcher=fail)
        marker=next(self.cache.rglob('failure.json'))
        marker.write_text('{"retry_after":"invalid"}')
        result=self.fetch()
        self.assertEqual(result['diagnostics']['status'],'verified',result)
        self.assertTrue(list(self.cache.rglob('failure.invalid-*')))

    def test_deadline_and_invalid_request_budget_do_not_call_provider(self):
        result=self.fetch(deadline=time.monotonic()-1)
        self.assertEqual(result['diagnostics']['reason'],'deadline_exhausted')
        self.assertEqual(self.calls,[])
        for count in (-1,1.5,True,121):
            self.assertEqual(self.fetch(max_requests=count)['diagnostics']['reason'],'invalid_scope_or_budget')

    def test_wrapper_timeout_terminates_direct_child_in_parent_group(self):
        child=Mock();child.communicate.side_effect=subprocess.TimeoutExpired('cli',1)
        child.poll.return_value=None;child.wait.side_effect=[subprocess.TimeoutExpired('cli',1),0]
        with patch('chanlun.iwencai_daily_repair.subprocess.Popen',return_value=child) as start:
            with self.assertRaisesRegex(RepairUnavailable,'provider_timeout'):
                _request(Path('/safe/runner.sh'),'query',1,500,1)
        self.assertFalse(start.call_args.kwargs['start_new_session'])
        child.terminate.assert_called_once();child.kill.assert_called_once()

    def test_relative_and_writable_runner_are_rejected(self):
        with self.assertRaisesRegex(RepairUnavailable,'absolute'):
            resolve_runner('relative.sh')
        runner=self.root/'runner.sh';runner.write_text('exit 0');runner.chmod(0o666)
        with self.assertRaisesRegex(RepairUnavailable,'unsafe_runner'):
            resolve_runner(runner)


class IwencaiArchivedReplayTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("CHANLUN_IWENCAI_REPLAY_DIR"),
                         "optional archived production evidence was not supplied")
    def test_archived_december11_reproduces_5461_canonical_rows(self):
        root = Path(os.environ["CHANLUN_IWENCAI_REPLAY_DIR"]).resolve()
        calls = []

        def offline(query, page, limit, timeout):
            kind = "range" if "每日前复权" in query else "2026-12-11"
            body = json.loads((root / "wencai" / kind / ("{:02}.json".format(page))).read_bytes())
            self.assertEqual(query, body["query"])
            calls.append((kind, page))
            return body

        with tempfile.TemporaryDirectory() as cache:
            result = fetch_daily_repair(root / "baseline.sqlite", "2026-12-11",
                cache_dir=cache, now=datetime(2026,12,22,14,10,tzinfo=CN),
                deadline=time.monotonic()+90, max_requests=36, fetcher=offline)
        expected = {row["instrument_id"]:row for row in
                    json.loads((root / "rows-12-11.json").read_bytes())}
        actual = {row["instrument_id"]:row for row in result["bars"]}
        self.assertEqual(len(actual),5461)
        self.assertEqual(set(actual),set(expected))
        self.assertEqual(len(calls),24)
        self.assertTrue(result["diagnostics"]["pages_complete"])
        fields = ("instrument_id","ts","open","high","low","close","volume","amount",
                  "adjustment","is_final","volume_unit","volume_raw_unit","volume_source",
                  "amount_unit","amount_source","amount_available")
        for instrument,row in actual.items():
            self.assertEqual({k:row[k] for k in fields},
                             {k:expected[instrument][k] for k in fields})
