"""Check the public margin summary against immutable in-memory partitions."""
from datetime import date
from hashlib import sha256
import json
import unittest

import pyarrow as pa
import pyarrow.parquet as pq

from equity_screen import build_screen


DAY = '2026-12-11'
PREVIOUS = '2026-12-10'


class MarginScreen(unittest.TestCase):
    def setUp(self):
        self.entries = {}
        self.state = {'base_cutoff': '2026-12-01', 'modules': {'margin_financing': self.entries}}
        self.files = {}
        self.reads = []

    def put(self, day, *, covered=True, total=2.2e12, status='complete', legacy=False, members=1682):
        timestamp = day + 'T16:20:00+08:00'
        stock = dict(date=date.fromisoformat(day), scope='ALL_A', latest_fetch_bjt=timestamp,
                     mrg_long_bal=1.063e12, mrg_long_bal_observed=3896 if covered else 1682,
                     margin_combined_cny=None, net_financing_1d_cny=-1005200817978)
        if not legacy:
            stock.update(margin_coverage_ok=covered, margin_sh_observed=1682, margin_sh_expected=1682,
                         margin_sz_observed=1859 if covered else 0, margin_sz_expected=1859,
                         margin_bj_observed=355 if covered else 0, margin_bj_expected=355,
                         margin_sh_matched=1682, margin_sz_matched=1859 if covered else 0,
                         margin_bj_matched=355 if covered else 0,
                         comparable_members_1d=members, comparable_net_financing_1d_cny=-740972969)
        rows = [stock]
        if total is not None:
            rows.append(dict(date=date.fromisoformat(day), scope='EDB_M0075992', latest_fetch_bjt=timestamp,
                             margin_combined_cny=total))
        sink = pa.BufferOutputStream()
        pq.write_table(pa.Table.from_pylist(rows), sink)
        raw = sink.getvalue().to_pybytes()
        digest = sha256(raw).hexdigest()
        path = f'margin_financing/trade_date={day}/part-{digest[:20]}.parquet'
        self.files['data/' + path] = raw
        entry = dict(path=path, sha256=digest, rows=len(rows), status=status)
        if not legacy:
            stock_digest = sha256(day.encode()).hexdigest()
            self.state['modules'].setdefault('stock_daily', {})[day] = dict(sha256=stock_digest)
            entry['margin_coverage'] = dict(ok=covered, stock_sha256=stock_digest,
                                            edb=total is not None and total > 0,
                                            reference_date=PREVIOUS if day == DAY else None)
        self.entries[day] = entry

    def summary(self):
        def read(path):
            if path.endswith('.parquet'):
                self.reads.append(path)
            return self.files.get(path)
        return json.loads(build_screen(self.state, read))['drilldown']['margin_financing']

    def test_exchanges_shared_members_and_latest_qualified_date(self):
        self.put('2026-12-07')
        self.put('2026-12-08')
        self.put('2026-12-09', total=None)
        self.put(PREVIOUS, covered=False)
        self.put(DAY, covered=False, status='deferred', total=None)
        block = self.summary()
        self.assertEqual(block['source_date'], DAY)
        self.assertEqual(block['status'], 'deferred')
        self.assertEqual(block['edb_status'], 'missing')
        self.assertEqual(block['latest_complete_date'], '2026-12-08')
        self.assertEqual(block['previous_available']['source_date'], '2026-12-08')
        self.assertEqual(block['previous_available']['edb_status'], 'available')
        self.assertEqual(self.reads, ['data/' + self.entries[d]['path'] for d in (DAY, '2026-12-08')])
        coverage = block['coverage']
        self.assertFalse(coverage['margin_coverage_ok'])
        self.assertEqual(coverage['mrg_long_bal_observed'], 1682)
        self.assertEqual(coverage['reference_date'], PREVIOUS)
        self.assertEqual(coverage['by_exchange'], {
            'SH': {'observed': 1682, 'expected': 1682, 'matched': 1682},
            'SZ': {'observed': 0, 'expected': 1859, 'matched': 0},
            'BJ': {'observed': 0, 'expected': 355, 'matched': 0},
        })
        sample = block['comparable_sample']
        self.assertEqual(sample['members_1d'], 1682)
        self.assertEqual(sample['net_financing_1d_cny'], -740972969)
        self.assertIn('共同样本', sample['basis'])
        self.assertNotIn('-1005200817978', json.dumps(block))
        self.assertNotIn('1063000000000', json.dumps(block))

    def test_wss_and_edb_coverage_are_independent(self):
        self.put(DAY)
        current = self.summary()
        self.assertEqual(current['gaps'], [])
        self.assertEqual(current['latest_complete_date'], DAY)
        self.assertNotIn('previous_available', current)
        self.put(DAY, covered=False)
        current = self.summary()
        self.assertEqual(current['status'], 'partial')
        self.assertEqual(current['edb_status'], 'available')
        self.assertIsNone(current['latest_complete_date'])
        self.put(DAY, total=0, members=0)
        current = self.summary()
        self.assertTrue(current['coverage']['margin_coverage_ok'])
        self.assertEqual(current['edb_status'], 'missing')
        self.assertIsNone(current['latest_complete_date'])
        self.assertIsNone(current['comparable_sample']['net_financing_1d_cny'])

    def test_stock_correction_invalidates_the_coverage_and_comparison(self):
        self.put('2026-12-09')
        self.put(PREVIOUS)
        self.put(DAY)
        for d in (DAY, PREVIOUS):
            self.entries[d]['margin_coverage']['stock_sha256'] = 'original'
            self.state['modules'].setdefault('stock_daily', {})[d] = dict(sha256='corrected')
        block = self.summary()
        self.assertFalse(block['coverage']['margin_coverage_ok'])
        self.assertEqual(block['edb_status'], 'available')
        self.assertIsNone(block['comparable_sample']['members_1d'])
        self.assertIsNone(block['comparable_sample']['net_financing_1d_cny'])
        self.assertEqual(block['latest_complete_date'], '2026-12-09')

    def test_absent_stock_hashes_are_not_a_match(self):
        self.put(DAY)
        del self.entries[DAY]['margin_coverage']['stock_sha256']
        del self.state['modules']['stock_daily'][DAY]
        block = self.summary()
        self.assertFalse(block['coverage']['margin_coverage_ok'])
        self.assertIsNone(block['comparable_sample']['members_1d'])
        self.assertIsNone(block['latest_complete_date'])
        old = json.loads(build_screen(self.state, self.files.get, research=False))
        self.assertTrue(old['drilldown']['margin_financing']['coverage']['margin_coverage_ok'])

    def test_legacy_summary_retains_its_fields_and_row_coverage(self):
        self.put(DAY, legacy=True)
        block = self.summary()
        self.assertNotIn('latest_complete_date', block)
        self.assertNotIn('comparable_sample', block)
        self.assertEqual(block['coverage'], {
            'partition_rows': 2, 'selected_rows': 2, 'timestamp_rows': 2,
            'observed': {'mrg_long_bal': 1, 'margin_combined_cny': 1},
        })
        self.assertEqual(block['gaps'], ['mrg_long_bal: 1/2 observed', 'margin_combined_cny: 1/2 observed'])
