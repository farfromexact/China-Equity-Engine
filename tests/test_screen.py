"""Exercise the Radar contract from offline partition bytes, including historical baselines."""
from datetime import date, datetime
from hashlib import sha256
import csv
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

import pyarrow as pa
import pyarrow.parquet as pq

from equity_screen import (BASE_PATH, RADAR_MANIFEST_PATH, SCREEN_PATH, SOURCE_MANIFEST,
                           build_screen, outputs_for, radar_manifest, registered, validate_screen)
from equity_stock_screen import ROW_PATHS, STOCK_PATH


DAY = '2026-12-02'
PREVIOUS = '2026-12-01'


def parquet(rows):
    sink = pa.BufferOutputStream()
    pq.write_table(pa.Table.from_pylist(rows), sink)
    return sink.getvalue().to_pybytes()


class Screen(unittest.TestCase):
    def setUp(self):
        self.files = {}
        self.state = {'base_cutoff': PREVIOUS, 'modules': {}}
        path = f'market_breadth/trade_date={PREVIOUS}/part-00000.parquet'
        raw = parquet([dict(date=date.fromisoformat(PREVIOUS), scope='ALL_A', member_count=4)])
        self.files[f'{BASE_PATH}/{path}'] = raw
        inventory = parquet([dict(module='market_breadth', source_date=date.fromisoformat(PREVIOUS),
                                  path=path, rows=1, sha256=sha256(raw).hexdigest())])
        self.files[f'{BASE_PATH}/partitions.parquet'] = inventory
        self.files[f'{BASE_PATH}/manifest.json'] = json.dumps({'inventory': {
            'file': 'partitions.parquet', 'sha256': sha256(inventory).hexdigest()}}).encode()

    def put(self, module, rows, day=DAY):
        raw = parquet([{**row, 'date': date.fromisoformat(day)} for row in rows])
        digest = sha256(raw).hexdigest()
        path = f'{module}/trade_date={day}/part-{digest[:20]}.parquet'
        self.files['data/'+path] = raw
        self.state['modules'].setdefault(module, {})[day] = dict(path=path, rows=len(rows), sha256=digest, status='complete')

    def summary(self):
        return json.loads(outputs_for(self.state, self.files.get)[SCREEN_PATH])

    def test_old_baseline_and_missing_today_are_separately_dated(self):
        old = self.summary()
        self.assertEqual(old['as_of_trade_date'], PREVIOUS)
        self.assertEqual(old['breadth']['row']['member_count'], 4)
        self.assertTrue(old['breadth']['source']['path'].startswith(BASE_PATH+'/'))
        self.put('index_daily', [dict(wind_code='000300.SH', close=100.0)])
        current = self.summary()['breadth']
        self.assertIsNone(current['row'])
        self.assertIsNone(current['source_date'])
        self.assertEqual(current['previous_available']['source_date'], PREVIOUS)
        self.assertEqual(current['previous_available']['source'], old['breadth']['source'])

    def test_style_reconciles_inputs_and_explains_time(self):
        codes = ['000300.SH','000852.SH']
        self.put('index_daily', [dict(wind_code=c, ret_1d_pct=1.0+i, ret_5d_pct=2.0+i,
                                     fetched_at_bjt=datetime.fromisoformat(DAY+'T16:00:00+08:00'))
                                 for i,c in enumerate(codes)])
        self.put('market_breadth', [dict(scope='ALL_A', member_count=5,
                                        latest_fetch_bjt=datetime.fromisoformat(DAY+'T16:02:00+08:00'))])
        self.put('analysis/style_relative_performance', [dict(small_minus_large_1d_pp=1.0,
                                                             small_minus_large_5d_pp=99.0,
                                                             small_minus_large_20d_pp=3.0)])
        screen = self.summary()
        style = screen['style']
        self.assertEqual(style['row'], {'small_minus_large_1d_pp': 1.0,
                                        'small_minus_large_5d_pp': None, 'small_minus_large_20d_pp': None})
        self.assertEqual(style['acquired_at_bjt'], DAY+'T16:02:00+08:00')
        self.assertTrue(any('unconfirmed' in g for g in style['gaps']))
        raw = outputs_for(self.state, self.files.get)
        self.assertIsNone(json.loads(raw[RADAR_MANIFEST_PATH])['as_of'])
        self.assertEqual(raw, outputs_for(self.state, self.files.get))

    def test_digest_validation_rejects_damaged_pair_and_inputs(self):
        outputs = outputs_for(self.state, self.files.get)
        state = json.loads(outputs[SOURCE_MANIFEST])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, raw in {**self.files, **outputs}.items():
                path = root/name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)
            validate_screen(root, state)
            for name in (RADAR_MANIFEST_PATH, SCREEN_PATH, STOCK_PATH, ROW_PATHS[-1]):
                path = root/name
                path.write_bytes(outputs[name]+b' ')
                with self.assertRaisesRegex(ValueError, 'Radar'):
                    validate_screen(root, state)
                path.write_bytes(outputs[name])
            part = next(p for p in self.files if p.endswith('part-00000.parquet'))
            (root/part).write_bytes(b'damaged')
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                validate_screen(root, state)

    def test_stock_screen_reconciles_all_rows_and_resolves_leads_in_text(self):
        days = ['2026-11-25','2026-11-26','2026-11-27','2026-11-30',PREVIOUS,DAY]
        self.state['calendar'] = days
        rows = [dict(wind_code=str(i)+'.SH', trade_status='停牌一天' if i==5 else '交易',
                     amt=0. if i==5 else 2e8, pct_chg=ret, mkt_cap_ard=None if i==4 else 1e9,
                     sw_l1=None if i==3 else 'SEC', universe_expected=6,
                     fetched_at_bjt=DAY+'T18:30:00+08:00')
                for i, ret in enumerate([10., -10., 0., 0., 0., 0.])]
        for day in days[:-1]:
            self.put('stock_daily', [{**r,'pct_chg':0.} for r in rows], day)
        self.put('stock_daily', list(reversed(rows)))
        self.put('market_breadth', [dict(scope='ALL_A', member_count=6, traded_count=5, return_count=5,
                                         up_count=1, down_count=1, flat_count=3, turnover_cny=1e9)])
        files = outputs_for(self.state, self.files.get)
        summary = json.loads(files[STOCK_PATH])
        self.assertEqual(summary['status'], 'computed')
        self.assertEqual(summary['latest_quote_fetch_bjt'], DAY+'T18:30:00+08:00')
        c = summary['coverage']
        self.assertEqual([c[k] for k in ('source_rows','valid_returns','industry_comparable','size_comparable',
                                         'both_comparable','valid_5d_returns')], [6,5,4,4,3,5])
        self.assertEqual(c['exclusions'], {'suspended':1})
        self.assertEqual([r['wind_code'] for r in summary['leads']], ['0.SH', '1.SH'])
        self.assertEqual(summary['method']['size_boundaries_cny'], [1e9]*4)
        codes = []
        for p in summary['row_parts']:
            raw = files[p['path']]
            self.assertEqual((p['bytes'],p['sha256']), (len(raw),sha256(raw).hexdigest()))
            records = list(csv.DictReader(StringIO(raw.decode())))
            self.assertEqual(len(records), p['rows'])
            codes.extend(r['wind_code'] for r in records)
        self.assertEqual(codes, sorted(r['wind_code'] for r in rows))
        for lead in summary['leads']:
            decoded = list(csv.DictReader(StringIO(files[lead['csv_path']].decode())))
            row = decoded[lead['csv_line']-2]
            self.assertEqual(row['wind_code'], lead['wind_code'])
            self.assertEqual(float(row['ret_5d_pct']), lead['pct_chg'])
            self.assertEqual(float(row['excess_industry_1d_pp']), lead['pct_chg'])
            self.assertEqual(float(row['amount_vs_prev5_mean']), 1)
        # A known missing session must not be replaced with an older observation.
        del self.state['modules']['stock_daily'][days[2]]
        missing = json.loads(outputs_for(self.state,self.files.get)[STOCK_PATH])
        self.assertEqual(missing['coverage']['valid_5d_returns'],0)
        self.assertEqual(missing['leads'],[])
        self.assertIsNone(missing['stock_partitions'][2]['source'])
        self.put('market_breadth', [dict(scope='ALL_A', member_count=6, up_count=9)])
        bad = json.loads(outputs_for(self.state,self.files.get)[STOCK_PATH])
        self.assertEqual((bad['status'],bad['breadth_check']['status']),('partial','mismatch'))
        self.put('stock_daily', [rows[0], rows[0]])
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            outputs_for(self.state, self.files.get)

    def test_optional_research_keeps_legacy_stock_artifacts_and_rejects_damaged_research_inputs(self):
        self.put('index_daily', [dict(wind_code='000852.SH', close=100.)])
        self.put('cross_asset', [dict(wind_code='X', close=70., asof_alignment='next_A_session')])
        files = outputs_for(self.state, self.files.get)
        current = json.loads(files[SCREEN_PATH])
        old_stocks = {}
        old = build_screen(self.state, self.files.get, old_stocks, research=False)
        context = current.pop('research_context')
        self.assertEqual(json.loads(old), current)
        for key in ('groups','etf','options','margin','futures'):
            self.assertIsNone(context[key])
        for name, payload in old_stocks.items():
            self.assertEqual(files[name], payload)
        state = {**self.state, 'artifacts': {'equity_screen': registered(old)}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, payload in {**self.files, **old_stocks, SCREEN_PATH:old,
                                  RADAR_MANIFEST_PATH:radar_manifest(old)}.items():
                path = root/name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(payload)
            validate_screen(root, state)
        self.files[context['sources']['cross_asset'][DAY]['source']['path']] = b'damaged'
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            self.summary()

    def test_distinct_membership_missing_flags_and_price_review(self):
        rows = [dict(wind_code=str(i)+'.SH', mkt_cap_ard=float(1300-i),
                     in_csi300=1 <= i <= 300, in_csi1000=i < 1000,
                     pre_close=10., close=11., pct_chg=10.) for i in range(1300)]
        rows[0]['pct_chg'] = 1.
        self.put('stock_daily', [dict(wind_code='0.SH', close=10.5)], PREVIOUS)
        self.put('stock_daily', rows)
        context = self.summary()['research_context']
        cap, small = context['groups']['pairs']
        self.assertEqual(cap['common_members'], 299)
        self.assertEqual(small['common_members'], 700)
        self.assertIsNone(cap['index_members']['up_pct'])
        self.assertEqual(context['price_checks']['prior_close_review'], ['0.SH'])
        self.assertEqual(context['price_checks']['return_review'], ['0.SH'])
        rows[0]['in_csi1000'] = None
        self.put('stock_daily', rows)
        self.assertIsNone(self.summary()['research_context']['groups']['pairs'][1]['common_members'])

    def test_etf_signed_contribution_and_missing_nav(self):
        products = [dict(wind_code=code, index_code='X', nav=2., unit_total=20.,
                         nav_source_confirmed=True, estimated_net_creation_cny=value)
                    for code, value in [('B', 20.), ('A', -30.), ('C', 10.)]]
        self.put('etf_flow', products)
        group = self.summary()['research_context']['etf']['by_index']['X']
        self.assertEqual(group['largest']['wind_code'], 'A')
        self.assertEqual((group['others_net_cny'], group['net_cny'], group['largest_share_of_abs_pct']),
                         (30., 0., 50.))
        products[1]['nav_source_confirmed'] = False
        self.put('etf_flow', products)
        group = self.summary()['research_context']['etf']['sample']
        self.assertEqual(group['usable'], 2)
        for key in ('net_cny', 'largest', 'others_net_cny', 'largest_share_of_abs_pct'):
            self.assertIsNone(group[key])

    def test_futures_roll_and_incomplete_totals(self):
        self.state['calendar'] = [PREVIOUS, DAY]
        contracts = [dict(product='IM', wind_code='IM'+str(i), delivery_month=i, close=100.,
                          spot_code='000852.SH', oi=10*i) for i in range(1, 6)]
        self.put('index_daily', [dict(wind_code='000852.SH', close=102.)])
        self.put('futures_daily', contracts[:4], PREVIOUS)
        self.put('futures_daily', contracts[1:])
        result = self.summary()['research_context']['futures']['products']['IM']
        self.assertTrue(result['front_changed'])
        self.assertEqual((result['dropped_codes'],result['new_codes']), (['IM1'],['IM5']))
        self.assertEqual(result['total_oi_change'], 40)
        self.assertEqual(result['contracts'][0]['basis_points'], -2.)
        self.assertIsNone(result['contracts'][-1]['oi_change'])
        self.put('futures_daily', contracts[1:4])
        result = self.summary()['research_context']['futures']['products']['IM']
        self.assertIsNone(result['total_oi_change'])
        self.assertIsNone(result['front_changed'])

    def test_option_identity_and_field_repair_time_are_independent_of_books(self):
        self.state['calendar'] = [PREVIOUS, DAY]
        expiry = '2026-12-18'
        late = '2026-12-03T10:37:00+08:00'
        chain = [dict(wind_code=code, underlying='X', expiry=expiry, strike_price=100.,
                      multiplier=100, call_put=side, volume=10., close=2., iv_pct=20.,
                      bid1=1., ask1=2., book_timestamp_bjt=DAY+'T14:59:59+08:00',
                      fetched_at_bjt=DAY+'T15:33:00+08:00', us_impliedvol_fetched_at_bjt=late)
                 for code, side in [('A','认购'),('B','认沽')]]
        chain[1]['book_timestamp_bjt'] = PREVIOUS+'T14:59:59+08:00'
        self.put('options_surface', chain)
        self.put('options_surface', [{**chain[0], 'iv_pct':15.}, {**chain[1], 'multiplier':101}], PREVIOUS)
        self.put('analysis/option_expiries', [dict(underlying='X', expiry=expiry, directory_contracts=2,
                                                  iv_count=2, atm_strike=100., atm_iv_pct=20.)])
        context = self.summary()['research_context']
        self.assertEqual(context['sources']['options_surface'][DAY]['acquired_at_bjt'], late)
        options = context['options']
        self.assertEqual(options['valid_books'], 1)
        a, b = [dict(zip(options['fixed_columns'], row)) for row in options['fixed_contracts']]
        self.assertEqual(a['change_pp'], 5.)
        self.assertFalse(b['same_contract'])
        self.assertIsNone(b['change_pp'])
        self.assertIsNone(b['book'])
        self.state['calendar'] = [DAY]
        options = self.summary()['research_context']['options']
        self.assertIsNone(options['fixed_contracts'][0][11])

    def test_units_from_verified_reference_and_legacy_layout(self):
        path = 'reference/cross_asset_units/part-00000.parquet'
        raw = parquet([dict(wind_code='G0000887', name='美国国债收益率2年', unit='年化百分数')])
        self.files[f'{BASE_PATH}/{path}'] = raw
        inventory = parquet([dict(module='reference/cross_asset_units', source_date=None, path=path,
                                  sha256=sha256(raw).hexdigest(), rows=1),
                             dict(module='ignored', source_date=date.fromisoformat(DAY), path='-', sha256='', rows=0)])
        self.files[f'{BASE_PATH}/partitions.parquet'] = inventory
        self.files[f'{BASE_PATH}/manifest.json'] = json.dumps({'inventory': {
            'file': 'partitions.parquet', 'sha256': sha256(inventory).hexdigest()}}).encode()
        self.put('cross_asset', [dict(wind_code=code, close=4.81, asof_alignment='same_A_session')
                                 for code in ['G0000887', 'UNKNOWN']])
        self.put('index_daily', [dict(wind_code='S', close=200.)])
        self.put('futures_daily', [dict(wind_code='IF1', product='IF', close=198., spot_code='S')])
        current = self.summary()['research_context']
        self.assertEqual(current['futures']['products']['IF']['contracts'][0]['basis_pct'], -1.)
        cross = current['cross_asset']
        self.assertEqual(cross['aligned'][0][-3:], ['美国国债收益率2年', '2Y', '年化百分数'])
        self.assertEqual(cross['aligned'][1][-3:], [None]*3)
        legacy = json.loads(outputs_for(self.state, self.files.get, extended=False)[SCREEN_PATH])
        self.assertEqual(legacy['research_context']['cross_asset']['columns'], cross['columns'][:-3])
        self.files[f'{BASE_PATH}/{path}'] = b'wrong dictionary'
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            self.summary()

    def test_etf_deferred_never_uses_previous_total_as_today(self):
        self.state['calendar'] = [PREVIOUS, DAY]
        row = dict(wind_code='X', index_code='Y', unit_total=10., nav=2., estimated_net_creation_cny=20.)
        self.put('etf_flow', [dict(row, nav_source_confirmed=True)], PREVIOUS)
        self.put('etf_flow', [dict(row, nav_source_confirmed=False)])
        self.state['modules']['etf_flow'][DAY]['status'] = 'deferred'
        etf = self.summary()['research_context']['etf']
        self.assertIsNone(etf['sample']['net_cny'])
        self.assertFalse(etf['flow_available'])
        self.assertEqual(etf['previous_session']['source_date'], PREVIOUS)
        self.assertEqual(etf['previous_session']['sample']['net_cny'], 20.)

    def test_etf_gap_and_unconfirmed_prior_never_form_daily_flow(self):
        from unittest.mock import Mock
        import equity_features
        import pandas as pd
        store = Mock()
        store.cutoff = PREVIOUS
        store.calendar.return_value = [PREVIOUS, DAY]
        row = dict(date=DAY, wind_code='X', unit_total=20., nav=2., nav_adj=2.,
                   fund_splitratio=1., nav_source_confirmed=True)
        for prior_day, confirmed, expected in [(PREVIOUS, False, None), ('2026-11-30', True, None),
                                                (PREVIOUS, True, 20.)]:
            store.history.return_value = pd.DataFrame([dict(row, date=prior_day, unit_total=10.,
                nav_source_confirmed=confirmed, estimated_net_creation_cny=1.)])
            result = equity_features.etf(store, DAY, pd.DataFrame([row])).iloc[0]
            if expected is None:
                self.assertTrue(pd.isna(result.estimated_net_creation_cny))
                self.assertTrue(pd.isna(result.share_change_units))
            else:
                self.assertEqual(result.estimated_net_creation_cny, expected)

    def test_later_cross_print_does_not_replace_aligned_value(self):
        self.state['calendar'] = [PREVIOUS, DAY]
        self.put('index_daily', [dict(wind_code='I', close=100.)])
        self.put('cross_asset', [dict(wind_code='X', close=40., asof_alignment='next_A_session')], PREVIOUS)
        self.put('cross_asset', [dict(wind_code='X', close=40., asof_alignment='next_A_session'),
                                 dict(wind_code='Y', close=50., asof_alignment='same_A_session')])
        cross = self.summary()['research_context']['cross_asset']
        self.assertEqual([(r[0], r[2], r[5]) for r in cross['aligned']], [('X', PREVIOUS, DAY), ('Y', DAY, DAY)])
        self.assertEqual(len(cross['later']), 1)
        later = dict(zip(cross['columns'], cross['later'][0]))
        self.assertTrue(later['repeat_close'])
        self.assertIsNone(later['a_trade_date'])
        self.state['calendar'].append('2026-12-03')
        cross = self.summary()['research_context']['cross_asset']
        self.assertEqual(cross['later'][0][5], '2026-12-03')

    def test_missing_day_and_legacy_registered_pair_remain_readable(self):
        missing = json.loads(outputs_for(self.state, self.files.get)[STOCK_PATH])
        self.assertEqual((missing['status'], missing['coverage']['source_rows']), ('missing', 0))
        raw = build_screen(self.state, self.files.get)
        legacy = {**self.state, 'artifacts': {'equity_screen': registered(raw)}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, data in {**self.files,SCREEN_PATH:raw,RADAR_MANIFEST_PATH:radar_manifest(raw)}.items():
                path = root/name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            validate_screen(root, legacy)
