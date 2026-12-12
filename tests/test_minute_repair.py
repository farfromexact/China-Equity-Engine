"""Offline checks for legacy futures minute files with Wind oi instead of position."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from equity_collect import Source
from equity_minutes import needs_position_repair, repair_positions
from equity_store import Store, digest


DAY = '2026-12-07'
MINUTES = 'futures_intraday_5m'
KEYS = ['timestamp_bjt', 'wind_code']
HALF_HOUR = 'futures_intraday_30m'
TIMES = [DAY + ' ' + value for value in ('10:00', '10:30', '11:00', '11:30', '13:30', '14:00', '14:30', '15:00')]


def wsi(times, **columns):
    return dict(codes=['IC2612.CFE'], fields=list(columns), data=list(columns.values()),
                times=times, id='supplement', finished=DAY + 'T16:25:00+08:00', error=0)


def bars(**columns):
    return pd.DataFrame({
        'date': [DAY, DAY],
        'timestamp_bjt': [DAY + 'T14:30:00+08:00', DAY + 'T15:00:00+08:00'],
        'wind_code': ['IC2612.CFE'] * 2,
        'request_id': ['original'] * 2,
        **columns,
    })


class MinuteRepair(unittest.TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()))

    def archive(self, frame):
        # Simulate the historical Parquet before Store.put normalized the native names.
        table = pa.Table.from_pandas(frame, preserve_index=False)
        path = self.store.live / 'old.parquet'
        pq.write_table(table, path)
        entry = dict(path=path.name, rows=len(table), status='complete', keys=KEYS, sha256=digest(path),
                     observed={key: len(table) - table[key].null_count for key in table.column_names})
        self.store.state['modules'][MINUTES] = {DAY: entry}
        self.store.save()
        return entry

    def test_legacy_projection_repair_and_retry(self):
        entry = self.archive(bars(position=[None, None], oi=[0, 15]))
        self.assertTrue(needs_position_repair(MINUTES, entry))
        self.assertFalse(needs_position_repair('futures_daily', entry))
        self.assertEqual(self.store.frame(MINUTES, DAY, ['position']).position.tolist(), [0, 15])
        self.assertEqual(self.store.history(MINUTES, '2026-12-08', 1, ['position']).position.tolist(), [0, 15])
        self.assertEqual(repair_positions(self.store, MINUTES, DAY), 2)
        repaired = self.store.status(MINUTES, DAY)
        self.assertFalse(needs_position_repair(MINUTES, repaired))
        self.assertEqual(repaired['observed']['position'], 2)
        saved = pq.ParquetFile(self.store.path(MINUTES, DAY)).read()
        self.assertEqual(saved['position'].to_pylist(), [0, 15])
        self.assertEqual(saved['oi'].to_pylist(), [0, 15])
        self.assertEqual(saved['request_id'].to_pylist(), ['original', 'original'])
        self.assertEqual(repair_positions(self.store, MINUTES, DAY), 0)
        self.assertEqual(self.store.status(MINUTES, DAY), repaired)

    def test_new_writes_and_mixed_aliases(self):
        self.store.put(MINUTES, DAY, bars(oi=[20, 21]), KEYS)
        self.assertEqual(self.store.status(MINUTES, DAY)['observed']['position'], 2)
        self.store.put('futures_intraday_30m', DAY, bars(position=[20, 21]), KEYS)
        projected = self.store.frame('futures_intraday_30m', DAY, ['oi'])
        self.assertEqual(projected.columns.tolist(), ['oi'])
        self.assertEqual(projected.oi.tolist(), [20, 21])
        self.archive(bars(position=[20, None], oi=[None, 21]))
        self.assertEqual(self.store.frame(MINUTES, DAY, ['position']).position.tolist(), [20, 21])
        self.assertEqual(repair_positions(self.store, MINUTES, DAY), 2)

    def test_conflicts_leave_observations_intact(self):
        entry = self.archive(bars(position=[None, 15], oi=[13, 16]))
        with self.assertRaisesRegex(ValueError, 'position and oi'):
            self.store.frame(MINUTES, DAY, ['position'])
        with self.assertRaisesRegex(ValueError, 'position and oi'):
            repair_positions(self.store, MINUTES, DAY)
        self.assertEqual(self.store.status(MINUTES, DAY), entry)
        entry = self.archive(bars(oi=[13, 16]))
        with self.assertRaisesRegex(ValueError, 'Conflicting'):
            self.store.put(MINUTES, DAY, bars(position=[13, 15]), KEYS)
        self.assertEqual(self.store.status(MINUTES, DAY), entry)

    def test_cross_check_daily_and_peer(self):
        entry = self.archive(bars(oi=[14, 15]))
        daily = pd.DataFrame([dict(date=DAY, wind_code='IC2612.CFE', oi=16)])
        self.store.put('futures_daily', DAY, daily, ['date', 'wind_code'])
        with self.assertRaisesRegex(ValueError, 'daily oi'):
            repair_positions(self.store, MINUTES, DAY)
        self.store.put('futures_intraday_30m', DAY, bars(position=[14, 16]), KEYS)
        with self.assertRaisesRegex(ValueError, 'futures_intraday_30m'):
            repair_positions(self.store, MINUTES, DAY)
        self.assertEqual(self.store.status(MINUTES, DAY), entry)

    def test_only_missing_contract_and_position_are_requested(self):
        timestamps = [stamp.replace(' ', 'T') + ':00+08:00' for stamp in TIMES]
        previous = pd.DataFrame(dict(date=DAY, wind_code='IC2612.CFE', timestamp_bjt=timestamps,
                                     request_id='original', close=100, position=[10] * 7 + [None]))
        complete = previous.assign(wind_code='IF2612.CFE', position=0)
        self.store.put(HALF_HOUR, DAY, pd.concat([previous, complete], ignore_index=True), KEYS)
        api = Mock()
        api.call.return_value = wsi([TIMES[0], DAY + 'T07:00:00Z'], oi=[999, 0])
        source = Source(api, self.store, DAY, DAY)
        source.directory = [{'wind_code': 'IC2612.CFE'}, {'wind_code': 'IF2612.CFE'}]
        patch = source.minutes(30)
        api.call.assert_called_once_with('wsi', 'IC2612.CFE', 'oi', DAY + ' 09:30:00',
                                         DAY + ' 15:00:00', 'BarSize=30;Fill=Blank')
        self.assertEqual(patch.position.tolist(), [0])
        self.store.put(HALF_HOUR, DAY, patch, KEYS)
        saved = self.store.frame(HALF_HOUR, DAY)
        self.assertEqual(len(saved), 16)
        self.assertTrue(saved.request_id.eq('original').all())
        self.assertTrue(saved.close.eq(100).all())
        self.assertEqual(saved.position_request_id.count(), 1)
        self.assertEqual(saved.position_request_id.dropna().item(), 'supplement')
        self.assertEqual(saved.position_fetched_at_bjt.dropna().item(), DAY + 'T16:25:00+08:00')
        self.assertEqual(saved.loc[saved.wind_code.eq('IC2612.CFE'), 'position'].tolist(), [10] * 7 + [0])
        self.assertTrue(source.minutes(30).empty)
        self.assertEqual(api.call.call_count, 1)

    def test_missing_bars_keep_existing_prices_and_key_format(self):
        original = bars(position=[None, 15], close=[100, 101])
        self.archive(original)
        api = Mock()
        api.call.return_value = wsi([DAY + 'T14:25:00', TIMES[-2], DAY + 'T15:00:00'],
                                    position=[1, 2, 3], close=[99, 200, 201])
        source = Source(api, self.store, DAY, DAY)
        source.directory = [{'wind_code': 'IC2612.CFE'}]
        patch = source.minutes(5)
        self.assertEqual(api.call.call_args.args[2], 'open,high,low,close,volume,amt,oi')
        self.assertEqual(patch.timestamp_bjt.tolist(), [DAY + 'T14:25:00+08:00', DAY + 'T14:30:00+08:00'])
        self.store.put(MINUTES, DAY, patch, KEYS)
        saved = self.store.frame(MINUTES, DAY).sort_values('timestamp_bjt')
        self.assertEqual(saved.position.tolist(), [1, 2, 15])
        self.assertEqual(saved.close.tolist(), [99, 100, 101])
        self.assertEqual(saved.request_id.tolist(), ['supplement', 'original', 'original'])

    def test_wsi_rejects_unrelated_bars_and_bad_shapes(self):
        api = Mock()
        source = Source(api, self.store, DAY, DAY)
        source.directory = [{'wind_code': 'IC2612.CFE'}]
        valid = wsi([TIMES[0]], close=[100], oi=[15])
        for response in (dict(valid, codes=['IC2701.CFE']), dict(valid, times=['2026-12-08T10:00:00']),
                         dict(valid, times=[DAY + 'T10:00:01']), dict(valid, data=[[100], []])):
            api.call.return_value = response
            self.assertTrue(source.minutes(30).empty)
        api.call.return_value = wsi([TIMES[0]], close=[100], oi=[15], position=[16])
        with self.assertRaisesRegex(ValueError, 'position and oi'):
            source.minutes(30)
