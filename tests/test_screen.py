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
