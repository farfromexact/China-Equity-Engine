"""Offline regression tests for option chain field recovery."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd

from equity_option_repair import option_gaps, repair_options


DAY = '2026-12-11'
FETCHED = '2026-12-12T09:00:00+08:00'


def contract(code, **overrides):
    row = dict(date=DAY, underlying='000300.SH', wind_code=code, expiry='2026-12-18',
               close=10, volume=100, oi=150, us_impliedvol=0.23, delta=-0.48,
               gamma=0.0, vega=0.01, theta=-0.003, request_id='original')
    return {**row, **overrides}


class OptionRepair(unittest.TestCase):
    def test_once_after_trade_date_confirm_missing_reference_price_and_iv(self):
        contracts = pd.DataFrame([contract('A'), contract('B', volume=0, close=None,
                                                         us_impliedvol=None)])
        self.assertFalse(option_gaps(contracts))
        self.assertEqual(option_gaps(contracts, confirm_closes=True),
                         {'close': ['B'], 'us_impliedvol': ['B']})
        src = SimpleNamespace(d=DAY, wss=Mock(return_value=pd.DataFrame()))
        repair_options(src, contracts, confirm_closes=True)
        src.wss.assert_called_once_with(['B'], ['close', 'us_impliedvol'])

    def test_missing_risk_fields_are_independent_of_prices_and_other_chains(self):
        contracts = pd.DataFrame([
            contract('A', us_impliedvol=None, gamma=None),
            contract('B', us_impliedvol=None, gamma=None, volume=0, close=None),
            contract('C', us_impliedvol=None),
            contract('D', underlying='000852.SH', us_impliedvol=None, gamma=None),
            contract('E', underlying='000016.SH'),
        ])
        self.assertEqual(option_gaps(contracts), {
            'close': ['B'], 'us_impliedvol': ['A', 'B', 'C', 'D'], 'gamma': ['A', 'B', 'D'],
        })
        calls = []

        def quotes(codes, fields):
            calls.append((codes, fields))
            return pd.DataFrame([
                dict(date=DAY, wind_code=code, request_id=f'new-{len(calls)}', fetched_at_bjt=FETCHED,
                     us_impliedvol=0.19, gamma=0.002, oi=999, close=11.0) for code in codes
            ])

        patch = repair_options(SimpleNamespace(d=DAY, wss=quotes), contracts)
        self.assertEqual(calls, [
            (['A'], ['us_impliedvol', 'gamma']),
            (['B'], ['close', 'us_impliedvol', 'gamma']),
            (['C'], ['us_impliedvol']),
            (['D'], ['us_impliedvol', 'gamma']),
        ])
        self.assertNotIn('oi', patch)
        self.assertNotIn('request_id', patch)
        self.assertTrue(patch.us_impliedvol_fetched_at_bjt.eq(FETCHED).all())
        self.assertEqual(patch.us_impliedvol_request_id.tolist(), ['new-1', 'new-2', 'new-3', 'new-4'])
        self.assertTrue(patch.loc[patch.wind_code.eq('C'), 'gamma_request_id'].isna().all())
        merged = patch.set_index('wind_code').combine_first(contracts.set_index('wind_code'))
        self.assertEqual(merged.at['A', 'close'], 10)
        self.assertEqual(merged.at['B', 'close'], 11)
        self.assertEqual(merged.at['B', 'close_request_id'], 'new-2')
        self.assertEqual(merged.at['C', 'gamma'], 0.0)
        self.assertEqual(merged.at['C', 'request_id'], 'original')
        self.assertFalse(option_gaps(merged.reset_index()))

    def test_sparse_vendor_blanks_and_expired_or_untraded_contracts_do_not_trigger_requests(self):
        contracts = pd.DataFrame([
            *[contract(str(i)) for i in range(19)],
            contract('thin', us_impliedvol=None, gamma=None),
            contract('expired', expiry=DAY, us_impliedvol=None, gamma=None, volume=None),
            contract('old', expiry='2026-11-30', us_impliedvol=None, gamma=None),
            contract('inactive', underlying='000016.SH', volume=0, close=None, us_impliedvol=None, gamma=None),
        ])
        source = SimpleNamespace(d=DAY, wss=Mock())
        for frame in (contracts, pd.DataFrame()):
            self.assertEqual(option_gaps(frame), {})
            self.assertTrue(repair_options(source, frame).empty)
        source.wss.assert_not_called()

    def test_chain_outage_includes_untraded_closes_only_on_the_affected_underlying(self):
        frame = pd.DataFrame([
            contract('A', delta=None),
            contract('B', volume=0, close=None),
            contract('C', volume=0, close=None),
            contract('D', underlying='000852.SH', volume=0, close=None),
        ])
        self.assertEqual(option_gaps(frame), {'delta': ['A'], 'close': ['B', 'C']})
        frame.loc[0, 'delta'] = -0.47
        self.assertEqual(option_gaps(frame), {})

    def test_old_partition_without_greeks_and_invalid_replies(self):
        frame = pd.DataFrame([contract('A', us_impliedvol=0.0)]).drop(columns=['gamma', 'theta'])
        self.assertEqual(option_gaps(frame), {'us_impliedvol': ['A'], 'gamma': ['A'], 'theta': ['A']})
        quote = dict(date=DAY, wind_code='A', us_impliedvol=float('inf'), gamma=-1.0, theta=-0.4,
                     request_id='patch', fetched_at_bjt=FETCHED)
        source = SimpleNamespace(d=DAY, wss=Mock(return_value=pd.DataFrame([quote])))
        patch = repair_options(source, frame)
        self.assertEqual(patch.to_dict('records'), [
            dict(date=DAY, wind_code='A', theta=-0.4, theta_request_id='patch', theta_fetched_at_bjt=FETCHED)
        ])
        source.wss.return_value = pd.DataFrame()
        self.assertTrue(repair_options(source, frame).empty)

    def test_invalid_keys_stop_before_wind_and_only_traded_missing_closes_are_requested(self):
        frame = pd.DataFrame([
            contract('A', close=None, volume=1, gamma=None), contract('B', oi=None),
            contract('C', close=None, volume=0), contract('D', volume=None),
        ])
        self.assertEqual(option_gaps(frame), {'close': ['A'], 'volume': ['D'], 'oi': ['B'], 'gamma': ['A']})
        source = SimpleNamespace(d=DAY, wss=Mock())
        for invalid in (frame.assign(date='2026-12-10'), frame.assign(wind_code='same')):
            with self.assertRaises(ValueError):
                repair_options(source, invalid)
        source.wss.assert_not_called()
