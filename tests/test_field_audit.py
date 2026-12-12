"""Offline coverage, retry coordination and atomic historical repairs."""
import tempfile
import unittest
from unittest.mock import Mock, patch

import pandas as pd

import data
from equity_store import Store


class FieldAudit(unittest.TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        self.day = '2026-12-02'
        self.module = 'sector_rotation'
        self.window = '2026-12-12/before_close'
        self.keys = ['date', 'level', 'wind_code']
        self.store.put(self.module, self.day, pd.DataFrame([
            dict(date=self.day, level=1, wind_code='A', amt=100, pct_chg=0.1,
                 request_id='original', turn=None, strength_rank=1),
            dict(date=self.day, level=1, wind_code='B', amt=200, pct_chg=0.0,
                 request_id='original', turn=5.0, strength_rank=2)
        ]), self.keys)

    def work(self, **options):
        return data.plan(self.store, [self.day], self.day, [self.module],
                         window=self.window, **options)

    def test_complete_is_audited_and_empty_reply_shared_across_terminals(self):
        work = self.work()
        self.assertIn('turn(1)', work[self.day][self.module])
        original = self.store.path(self.module, self.day)
        with patch.object(data.Source, 'wss', return_value=pd.DataFrame()) as wss:
            data.run(self.store, None, work, '2026-12-12', window=self.window)
            wss.assert_called_once_with(['A'], ['turn'])
        self.store = Store(self.store.live)
        self.assertEqual(self.store.path(self.module, self.day), original)
        self.assertEqual(self.store.status(self.module, self.day)['status'], 'deferred')
        self.assertFalse(self.work())
        self.assertEqual(self.work(retry_pending=True), work)
        self.window = '2026-12-12/after_close'
        self.assertEqual(self.work(), work)
        patch_row = dict(date=self.day, wind_code='A', turn=2.0, request_id='repair',
                         fetched_at_bjt='2026-12-12T15:05:00+08:00')
        with patch.object(data.Source, 'wss', return_value=pd.DataFrame([patch_row])):
            data.run(self.store, None, work, '2026-12-12', window=self.window)
        rows = self.store.frame(self.module, self.day)
        self.assertEqual(rows.turn.tolist(), [2.0, 5.0])
        self.assertEqual(rows.strength_rank.tolist(), [1, 2])
        self.assertTrue(rows.request_id.eq('original').all())
        self.assertEqual(rows.turn_request_id.iloc[0], 'repair')
        self.assertFalse(self.work())
        self.assertNotIn('checked_window_bjt', self.store.status(self.module, self.day))

    def test_recent_window_and_explicit_older_date(self):
        sessions = list(pd.bdate_range(self.day, periods=21).strftime('%Y-%m-%d'))
        def scan(days, single=None):
            work = data.plan(self.store, days, days[-1], [self.module], one_day=single)
            return work.get(self.day)
        self.assertTrue(scan(sessions[:-1]))
        self.assertFalse(scan(sessions))
        self.assertTrue(scan(sessions, self.day))

    def test_derived_failure_does_not_publish_partial_batch(self):
        original = self.store.state_file.read_bytes()
        prior = self.store.status(self.module, self.day).copy()
        late = Mock(side_effect=RuntimeError('rebuild failed'))
        with self.assertRaisesRegex(RuntimeError, 'rebuild failed'), self.store.batch():
            self.store.mark(self.module, self.day, 'partial')
            self.assertEqual(Store(self.store.live).status(self.module, self.day), prior)
            late()
        self.assertEqual(self.store.state_file.read_bytes(), original)
        self.assertEqual(self.store.status(self.module, self.day), prior)
