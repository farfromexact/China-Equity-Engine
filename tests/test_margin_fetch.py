"""Check dated EDB and per-security margin repairs without using Wind."""
import unittest
from unittest.mock import Mock, patch

import pandas as pd

from equity_collect import MARGIN_FIELDS, Source


DAY = '2026-12-11'
FETCHED = '2026-12-12T08:00:01+08:00'


def source_for(stocks, *, total=None, coverage=None, stock_sha='current', today='2026-12-12'):
    margins = [] if total is None else [
        dict(date=DAY, scope='EDB_M0075992', margin_combined_cny=total)
    ]
    frames = {'stock_daily': pd.DataFrame(stocks), 'margin_financing': pd.DataFrame(margins)}
    entries = {'stock_daily': {'sha256': stock_sha}, 'margin_financing': {'margin_coverage': coverage or {}}}
    store = Mock()
    store.frame.side_effect = lambda module, day: frames[module]
    store.status.side_effect = lambda module, day: entries[module]
    return Source(Mock(), store, DAY, today)


class MarginFetch(unittest.TestCase):
    def test_first_snapshot_fetches_entire_universe_and_omits_empty_or_unverified_rows(self):
        source = source_for([dict(wind_code=code) for code in 'ABC'], total=100)
        quotes = pd.DataFrame([
            dict(date=DAY, wind_code='A', mrg_long_bal=0, request_id='a', fetched_at_bjt=FETCHED),
            dict(date=DAY, wind_code='B', mrg_long_bal=None, request_id='b', fetched_at_bjt=FETCHED),
            dict(date=DAY, wind_code='C', mrg_long_bal=50, request_id=None, fetched_at_bjt=FETCHED),
        ])
        with patch('equity_collect.expected_codes') as expected, patch.object(source, 'wss', return_value=quotes) as request:
            extra, total = source.margin()
        expected.assert_not_called()
        request.assert_called_once_with(['A', 'B', 'C'], MARGIN_FIELDS)
        source.api.call.assert_not_called()
        self.assertIsNone(total)
        self.assertEqual(extra.to_dict('records'), [
            dict(date=DAY, wind_code='A', mrg_long_bal=0, mrg_long_bal_request_id='a',
                 mrg_long_bal_fetched_at_bjt=FETCHED, margin_fetched_at_bjt=FETCHED)
        ])

    def test_repairs_only_missing_expected_balances_and_preserves_other_evidence(self):
        stocks = [dict(wind_code='A', mrg_long_bal=10),
                  dict(wind_code='B', mrg_short_bal=30, mrg_short_bal_request_id='original'),
                  dict(wind_code='C')]
        source = source_for(stocks, total=123, coverage={'ok': True, 'stock_sha256': 'stale'})
        response = pd.DataFrame([dict(date=DAY, wind_code='B', mrg_long_bal=50, mrg_short_bal=99,
                                     request_id='repair', fetched_at_bjt=FETCHED)])
        with patch('equity_collect.expected_codes', return_value={'A', 'B', 'old'}), \
                patch.object(source, 'wss', return_value=response) as request:
            extra, total = source.margin()
        request.assert_called_once_with(['B'], [f for f in MARGIN_FIELDS if f != 'mrg_short_bal'])
        self.assertNotIn('mrg_short_bal', extra)
        self.assertNotIn('mrg_short_bal_request_id', extra)
        self.assertEqual(extra.at[0, 'mrg_long_bal'], 50)
        self.assertEqual(extra.at[0, 'mrg_long_bal_request_id'], 'repair')
        self.assertIsNone(total)

    def test_trusted_stock_coverage_fetches_only_the_missing_edb_total(self):
        source = source_for([dict(wind_code='A')], coverage={'ok': True, 'stock_sha256': 'current'})
        source.api.call.return_value = dict(error=0, codes=['M0075992'], fields=['close'], times=[DAY],
                                            data=[[20000]], id='total', finished=FETCHED)
        extra, total = source.margin()
        source.api.call.assert_called_once_with('edb', 'M0075992', DAY, DAY, '')
        source.store.frame.assert_called_once_with('margin_financing', DAY)
        self.assertTrue(extra.empty)
        self.assertEqual(total['close'], 20000)
        self.assertEqual(total['fetched_at_bjt'], FETCHED)

    def test_absent_stock_fingerprint_is_not_proof_of_complete_coverage(self):
        source = source_for([dict(wind_code='A')], total=100, coverage={'ok': True}, stock_sha=None)
        with patch.object(source, 'wss', return_value=pd.DataFrame()) as request:
            self.assertTrue(source.margin()[0].empty)
        request.assert_called_once_with(['A'], MARGIN_FIELDS)

    def test_stale_invalid_or_carried_edb_total_is_rejected(self):
        source = source_for([], total=0, today=DAY)
        source.store.history.return_value = pd.DataFrame([dict(scope='EDB_M0075992', margin_combined_edb_raw=42)])
        for date, close in [('2026-12-10', 100), (DAY, 0), (DAY, -1), (DAY, float('inf')), (DAY, 42)]:
            with self.subTest(date=date, close=close):
                source.api.call.return_value = dict(error=0, codes=['M0075992'], fields=['close'], times=[date],
                                                    data=[[close]], id='total', finished=FETCHED)
                extra, total = source.margin()
                self.assertTrue(extra.empty)
                self.assertFalse(total)
        self.assertEqual(source.api.call.call_count, 5)
