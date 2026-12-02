"""Exercise the Radar contract from offline partition bytes, including historical baselines."""
from datetime import date, datetime
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest

import pyarrow as pa
import pyarrow.parquet as pq

from equity_screen import (BASE_PATH, RADAR_MANIFEST_PATH, SCREEN_PATH, SOURCE_MANIFEST,
                           outputs_for, validate_screen)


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

    def put(self, module, rows):
        raw = parquet([{**row, 'date': date.fromisoformat(DAY)} for row in rows])
        digest = sha256(raw).hexdigest()
        path = f'{module}/trade_date={DAY}/part-{digest[:20]}.parquet'
        self.files['data/'+path] = raw
        self.state['modules'][module] = {DAY: dict(path=path, rows=len(rows), sha256=digest, status='complete')}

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
            for name in (RADAR_MANIFEST_PATH, SCREEN_PATH):
                path = root/name
                path.write_bytes(outputs[name]+b' ')
                with self.assertRaisesRegex(ValueError, 'Radar'):
                    validate_screen(root, state)
                path.write_bytes(outputs[name])
            part = next(p for p in self.files if p.endswith('part-00000.parquet'))
            (root/part).write_bytes(b'damaged')
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                validate_screen(root, state)
