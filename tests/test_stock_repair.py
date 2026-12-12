"""Offline regressions for delayed stock and industry observations."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from equity_collect import Source
from equity_stock_repair import repair_quotes, sector_gaps, stock_gaps, wss_patch
from equity_store import Store


DAY = '2026-12-08'
FETCHED = '2026-12-09T16:00:00+08:00'


class StockRepair(unittest.TestCase):
    def test_only_missing_cells_are_requested_and_legacy_receipts_survive(self):
        codes = ['000001.SZ', '000002.SZ', '000003.SZ', '000004.SZ']
        original = pd.DataFrame({
            'date': DAY, 'wind_code': codes, 'pct_chg': [0, 1, None, None],
            'amt': [0, 100, 200, None], 'mkt_cap_ard': [None, 20, None, None],
            'maxupordown': [None, None, 0, None], 'request_id': 'core',
            'wss_quote_request_id': 'extension',
        })
        self.assertEqual(stock_gaps(original), {
            'mkt_cap_ard': [codes[0], codes[2]], 'maxupordown': codes[:2],
        })
        calls = []

        def quotes(batch, fields, options):
            calls.append((batch, fields, options))
            return pd.DataFrame([dict(date=DAY, wind_code=code, mkt_cap_ard=100, maxupordown=-1,
                                      request_id='patch-' + code, fetched_at_bjt=FETCHED) for code in batch])

        source = Mock(d=DAY, wss=Mock(side_effect=quotes))
        patch = repair_quotes(source, 'stock_daily', original)
        self.assertCountEqual(calls, [
            ([codes[0]], ['mkt_cap_ard', 'maxupordown'], ';industryType=1'),
            ([codes[1]], ['maxupordown'], ';industryType=1'),
            ([codes[2]], ['mkt_cap_ard'], ';industryType=1'),
        ])
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            keys = ['date', 'wind_code']
            store.put('stock_daily', DAY, original, keys)
            store.put('stock_daily', DAY, patch, keys)
            final = store.frame('stock_daily', DAY)
        self.assertTrue(final.request_id.eq('core').all())
        self.assertTrue(final.wss_quote_request_id.eq('extension').all())
        self.assertEqual(final.mkt_cap_ard.iloc[:3].tolist(), [100, 20, 100])
        self.assertEqual(final.maxupordown.iloc[:3].tolist(), [-1, -1, 0])
        self.assertEqual(final.mkt_cap_ard_request_id.iloc[0], 'patch-' + codes[0])
        self.assertEqual(final.maxupordown_fetched_at_bjt.iloc[1], FETCHED)
        self.assertTrue(pd.isna(final.mkt_cap_ard_request_id.iloc[1]))
        self.assertTrue(pd.isna(final.maxupordown_request_id.iloc[2]))
        self.assertEqual(stock_gaps(final), {})
        self.assertTrue(repair_quotes(source, 'stock_daily', final).empty)
        self.assertEqual(len(calls), 3)

    def test_missing_legacy_columns_use_normal_wss_batches(self):
        codes = [f'{i:06}.SZ' for i in range(1, 502)]
        frame = pd.DataFrame(dict(date=DAY, wind_code=codes, pct_chg=1.0))
        api = Mock()

        def response(method, targets, fields, options):
            self.assertEqual(method, 'wss')
            self.assertEqual(fields, 'mkt_cap_ard,maxupordown')
            self.assertIn('tradeDate=20261208', options)
            batch = targets.split(',')
            return dict(error=0, codes=batch, fields=fields.split(','),
                        data=[[1.0] * len(batch), [0] * len(batch)], id=batch[0], finished=FETCHED)

        api.call.side_effect = response
        patch = repair_quotes(Source(api, None, DAY, '2026-12-09'), 'stock_daily', frame)
        self.assertEqual(api.call.call_count, 2)
        self.assertEqual(patch.wind_code.tolist(), codes)
        self.assertTrue(patch.maxupordown.eq(0).all())
        self.assertEqual(patch.maxupordown_request_id.iloc[-1], codes[-1])
        self.assertFalse(stock_gaps(frame.drop(columns='pct_chg')))

    def test_sector_skips_inactive_industries_and_preserves_level(self):
        frame = pd.DataFrame({
            'date': DAY, 'wind_code': ['A.SI', 'B.SI', 'C.SI', 'D.SI'],
            'level': [1, 2, 2, 2], 'close': 100.0, 'observed_members': [3, None, 4, 5],
            'pct_chg': [None, None, 0.0, 1.0], 'amt': [None, None, 0.0, 10.0],
            'turn': [None, None, None, 0.1],
        })
        self.assertEqual(sector_gaps(frame), {
            'pct_chg': ['A.SI'], 'amt': ['A.SI'], 'turn': ['A.SI', 'C.SI'],
        })
        self.assertIn('B.SI', sector_gaps(frame.drop(columns='observed_members'))['pct_chg'])

        def quotes(codes, fields):
            return pd.DataFrame([dict(date=DAY, wind_code=code, pct_chg=-2.3, turn=0, amt=-1,
                                      request_id='sector', fetched_at_bjt=FETCHED) for code in codes])

        patch = repair_quotes(Mock(d=DAY, wss=quotes), 'sector_rotation', frame)
        self.assertEqual(patch.level.tolist(), [1, 2])
        self.assertNotIn('amt', patch)
        self.assertNotIn('amt_request_id', patch)
        self.assertEqual(patch.turn.tolist(), [0, 0])
        self.assertTrue(pd.isna(patch.pct_chg.iloc[1]))
        self.assertEqual(patch.pct_chg_request_id.iloc[0], 'sector')

    def test_invalid_observations_never_create_receipts_or_new_rows(self):
        source = Mock(d=DAY)
        source.wss.return_value = pd.DataFrame([
            dict(wind_code='A', date=DAY, mkt_cap_ard=0, maxupordown=2, request_id='bad',
                 fetched_at_bjt=FETCHED),
            dict(wind_code='B', date=DAY, mkt_cap_ard=float('inf'), maxupordown=None,
                 request_id='empty', fetched_at_bjt=FETCHED),
            dict(wind_code='C', date=DAY, mkt_cap_ard=2, maxupordown=1, request_id=None,
                 fetched_at_bjt=FETCHED),
        ])
        gaps = dict.fromkeys(['mkt_cap_ard', 'maxupordown'], ['A', 'B', 'C'])
        self.assertTrue(wss_patch(source, gaps).empty)
        source.wss.return_value = source.wss.return_value.assign(date='2026-12-09')
        with self.assertRaisesRegex(ValueError, 'Wrong source date'):
            wss_patch(source, gaps)
