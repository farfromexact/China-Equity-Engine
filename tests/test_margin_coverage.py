"""Source-date disclosure, missing venues and rolling estimates, without Wind."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

import data
from equity_collect import Source
from equity_margin import LOCAL_MARGIN, expected_codes, current_check, scope_coverage
from equity_store import Store
from equity_publish import merged_margin_dates, stage_merged_margins
from equity_validate import verify_partition


MODULE = 'margin_financing'
FIRST, GAP, NEXT = '2026-12-02', '2026-12-03', '2026-12-04'
WINDOW = '2026-12-05/before_close'
CODES = ['A.SH', 'B.SZ', 'C.BJ']


def stocks(day, values):
    return pd.DataFrame(dict(date=day, wind_code=CODES, mrg_long_bal=values, universe_expected=3,
                             in_sse50=[True, False, False], fetched_at_bjt=day+'T16:00:00+08:00'))


def total(day):
    return dict(date=day, close=42., request_id='dated-edb', fetched_at_bjt=day+'T16:00:00+08:00')


class MarginCoverage(unittest.TestCase):
    def setUp(self):
        self.s = Store(self.enterContext(tempfile.TemporaryDirectory()))
        self.s.base.clear()
        self.s.calendar([FIRST, GAP, NEXT])
        self.s.put('stock_daily', FIRST, stocks(FIRST,[100.,200.,300.]), data.TWO)
        data.features.rebuild_margins(self.s, FIRST, total(FIRST))
        self.s.put('stock_daily', GAP, stocks(GAP,[98.,None,None]), data.TWO)

    def get(self, day=GAP):
        return self.s.frame(MODULE,day).set_index('scope')

    def test_edb_only_cannot_close_partial_wss_or_restore_stale_derived_cells(self):
        stale = pd.DataFrame([dict(date=GAP, scope='ALL_A', mrg_long_bal=98.,
                                   net_financing_1d_cny=-502., net_financing_5d_cny=-500.,
                                   net_financing_20d_cny=-501., net_financing_return_corr_20d=.78,
                                   top5_financing_share_pct=80., balance_increase_on_index_decline=0.,
                                   financing_buy_minus_repay=-2.)])
        self.s.put(MODULE,GAP,stale,['date','scope'])
        src = Source(None,self.s,GAP,NEXT)
        with patch.object(src, 'margin', return_value=(pd.DataFrame(),total(GAP))):
            data.run_module(MODULE,src)
        entry = self.s.status(MODULE,GAP)
        self.assertEqual(entry['status'],'deferred')
        self.assertTrue(entry['margin_coverage']['edb'])
        self.assertFalse(entry['margin_coverage']['ok'])
        frame = self.get()
        row = frame.loc['ALL_A']
        self.assertTrue(row[stale.columns.difference(['date','scope'])].isna().all())
        self.assertEqual((row.comparable_members_1d,row.comparable_net_financing_1d_cny),(1,-2))
        self.assertEqual(frame.at['000016.SH','net_financing_1d_cny'],-2)
        self.assertEqual(frame.at['EDB_M0075992','margin_combined_cny'],42e8)
        self.assertEqual(self.s.frame('stock_daily',GAP).mrg_long_bal.sum(),98)

    def test_delayed_patch_refreshes_following_date_once_and_keeps_edb(self):
        data.features.rebuild_margins(self.s,GAP,total(GAP))
        self.s.put('stock_daily',NEXT,stocks(NEXT,[99.,204.,305.]),data.TWO)
        data.features.rebuild_margins(self.s,NEXT,total(NEXT))
        self.assertTrue(pd.isna(self.get(NEXT).at['ALL_A','net_financing_1d_cny']))
        self.assertEqual(self.get(NEXT).at['ALL_A','comparable_net_financing_1d_cny'],1)
        new = stocks(GAP,[None,202.,303.]).iloc[1:][['date','wind_code','mrg_long_bal']]
        with patch.object(Source,'margin',return_value=(new,None)) as live, \
                patch.object(data.features,'rebuild_margins',wraps=data.features.rebuild_margins) as rebuild:
            data.run(self.s,None,{GAP:{MODULE:'deferred'}},NEXT,window=WINDOW)
            live.assert_called_once()
            self.assertEqual(rebuild.call_count,2)
        self.assertEqual(self.s.status(MODULE,GAP)['status'],'complete')
        self.assertEqual(self.get().at['EDB_M0075992','request_id'],'dated-edb')
        self.assertEqual(self.get().at['ALL_A','net_financing_1d_cny'],3)
        self.assertEqual(self.get(NEXT).at['ALL_A','net_financing_1d_cny'],5)
        self.assertEqual(self.get(NEXT).at['ALL_A','comparable_members_1d'],3)

    def test_consecutive_missing_venues_and_manifest_only_repeat(self):
        data.features.rebuild_margins(self.s,GAP,total(GAP),checked_window=WINDOW)
        partial = stocks(NEXT,[101.,None,None])
        self.s.put('stock_daily',NEXT,partial,data.TWO)
        self.assertEqual(expected_codes(self.s,NEXT,partial),set(CODES))
        data.features.rebuild_margins(self.s,NEXT,checked_window=WINDOW)
        self.assertEqual(current_check(self.s,NEXT)['reference_date'],FIRST)
        with patch.object(self.s,'frame',side_effect=AssertionError('unchanged data read')):
            self.assertFalse(data.plan(self.s,self.s.calendar(),NEXT,[MODULE],window=WINDOW))
            later=data.plan(self.s,self.s.calendar(),NEXT,[MODULE],window='2026-12-05/after_close')
            self.assertEqual(set(later),{GAP,NEXT})
        self.s.put('stock_daily',NEXT,stocks(NEXT,[101.,203.,309.]),data.TWO)
        self.assertIsNone(current_check(self.s,NEXT))
        plan=data.plan(self.s,self.s.calendar(),NEXT,[MODULE],window=WINDOW)
        self.assertEqual(plan,{NEXT:{MODULE:LOCAL_MARGIN}})

    def test_legacy_false_complete_with_total_is_scheduled(self):
        old=pd.DataFrame([dict(date=GAP,scope='ALL_A',mrg_long_bal=98.),
                          dict(date=GAP,scope='EDB_M0075992',margin_combined_cny=42e8)])
        self.s.put(MODULE,GAP,old,['date','scope'])
        plan=data.plan(self.s,[GAP],GAP,[MODULE],window=WINDOW)
        self.assertIn('覆盖不足',plan[GAP][MODULE])

    def test_replacements_cannot_mask_a_missing_market_and_small_turnover_is_tolerated(self):
        codes=[f'{i}.SH' for i in range(100)]
        group=pd.DataFrame({'mrg_long_bal':[100.]*100},index=codes)
        self.assertTrue(scope_coverage(group,set(codes[:-1]+['old.SH']),whole=True)['margin_coverage_ok'])
        self.assertFalse(scope_coverage(group,set(codes+['old.BJ']),whole=True)['margin_coverage_ok'])

    def test_publication_rejects_unsafe_values_even_if_file_hash_matches(self):
        data.features.rebuild_margins(self.s,GAP,total(GAP))
        row=self.s.status(MODULE,GAP)
        tainted=self.s.frame(MODULE,GAP)
        tainted.loc[tainted.scope.eq('ALL_A'),'net_financing_1d_cny']=-502
        self.s.put(MODULE,GAP,tainted,row['keys'],status='deferred',replace_rows=True,
                   margin_coverage=row['margin_coverage'])
        entry=self.s.status(MODULE,GAP)
        with self.assertRaisesRegex(ValueError,'Incomplete margin sample'):
            verify_partition(self.s.path(MODULE,GAP).read_bytes(),entry['path'],GAP,entry)

    def test_merge_rebuilds_next_session_from_other_terminals_correction(self):
        data.features.rebuild_margins(self.s,GAP,total(GAP))
        self.s.put('stock_daily',NEXT,stocks(NEXT,[99.,204.,305.]),data.TWO)
        data.features.rebuild_margins(self.s,NEXT,total(NEXT))
        remote = deepcopy(self.s.state)
        self.s.put('stock_daily',GAP,stocks(GAP,[98.,202.,303.]),data.TWO)
        data.features.rebuild_margins(self.s,GAP,total(GAP))
        local = deepcopy(self.s.state)
        for m in (MODULE,'stock_daily'):
            local['modules'][m].pop(NEXT)
        state = deepcopy(self.s.state)
        self.assertEqual(list(merged_margin_dates(state,[local,remote])),[NEXT])
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        def read(path):
            return (self.s.live / path.removeprefix('data/')).read_bytes()
        with patch('equity_publish.index_file') as stage:
            stage_merged_margins(None,None,tmp,state,[local,remote],read)
            stage.assert_called_once()
        result=Store(tmp/'data').frame(MODULE,NEXT).set_index('scope')
        self.assertEqual(result.at['ALL_A','net_financing_1d_cny'],5)
        self.assertEqual(result.at['ALL_A','comparable_members_1d'],3)

    def test_twenty_day_correlation_needs_twenty_consecutive_valid_changes(self):
        dates = list(pd.bdate_range(FIRST, periods=21).strftime('%Y-%m-%d'))
        self.s.calendar(dates)
        for i, day in enumerate(dates[1:],1):
            self.s.put('stock_daily',day,stocks(day,[100.+i*i,200.,300.]),data.TWO,replace_rows=True)
            ix=pd.DataFrame([dict(date=day,wind_code='000300.SH',ret_1d_pct=float(i))])
            self.s.put('index_daily',day,ix,data.TWO)
            data.features.rebuild_margins(self.s,day,total(day))
        self.assertAlmostEqual(self.get(dates[-1]).at['ALL_A','net_financing_return_corr_20d'],1.)
        self.s.put('stock_daily',GAP,stocks(GAP,[101.,None,None]),data.TWO,replace_rows=True)
        data.features.rebuild_margins(self.s,GAP)
        data.features.rebuild_margins(self.s,dates[-1])
        self.assertTrue(pd.isna(self.get(dates[-1]).at['ALL_A','net_financing_return_corr_20d']))
