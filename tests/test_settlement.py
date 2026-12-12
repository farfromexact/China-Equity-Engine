"""Offline end-to-end planning and repair of adjacent index futures sessions."""
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

import data
from equity_collect import BLANK
from equity_settlement import BASIS, DAILY, LOCAL_CHECK, RECHECK
from equity_store import Store


DAY, NEXT, LATER = '2026-12-04', '2026-12-07', '2026-12-08'
WINDOW = NEXT + '/after_close'
IF, IC, IM = 'IF2612.CFE', 'IC2701.CFE', 'IM2612.CFE'


class Quotes:
    def __init__(self, replies, **overrides):
        self.replies = replies
        self.overrides = overrides
        self.calls = []

    def call(self, method, codes, field, start, end, options):
        assert (method, field, start, end, options) == ('wsd', 'settle', DAY, DAY, BLANK)
        batch = codes.split(',')
        self.calls.append(batch)
        return dict(codes=batch, fields=[field], error=0, times=[start], id='verified',
                    finished=NEXT+'T15:33:02+08:00',
                    data=[[self.replies[c] for c in batch]]) | self.overrides


class Settlement(unittest.TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        self.days = [DAY, NEXT]
        self.store.calendar(self.days)
        first = pd.DataFrame([
            dict(date=DAY, wind_code=c, settle=v, close=99., request_id='first',
                 settle_request_id='old', settle_fetched_at_bjt=DAY+'T15:15:00+08:00')
            for c, v in [(IF, 4008.1818), (IC, 6000.03), (IM, 5100.), ('IH2612.CFE', 3000.)]
        ])
        self.store.put(DAILY, DAY, first, data.TWO)
        self.store.put(BASIS, DAY, first.assign(basis_points=2.), data.TWO)
        self.second = pd.DataFrame([
            dict(date=NEXT, wind_code=c, settle=100., pre_settle=v)
            for c, v in [(IF, 4008.), (IC, 6000.), (IM, 5100.), ('IH2706.CFE', 3333.)]
        ])

    def plan(self, retry=False, window=WINDOW, **kwargs):
        return data.plan(self.store, self.days, self.days[-1], [DAILY],
                         window=window, retry_pending=retry, **kwargs)

    def collect(self, api, **kwargs):
        work = self.plan(**kwargs)
        self.assertEqual(work, {DAY: {DAILY: RECHECK}})
        data.run(self.store, api, work, NEXT, window=WINDOW, retry_pending=kwargs.get('retry', False))

    def test_new_day_repairs_prior_session_in_same_run_and_only_once(self):
        api = Quotes({IF: 4008., IC: 6000.})
        work = self.plan()
        self.assertEqual(set(work), {NEXT})

        def publish_new_day(module, src, *args, **kwargs):
            self.assertEqual((module, src.d), (DAILY, NEXT))
            return self.store.put(module, NEXT, self.second, data.TWO)

        with patch.object(data, 'run_module', side_effect=publish_new_day):
            data.run(self.store, api, work, NEXT, window=WINDOW)
        self.assertEqual(api.calls, [[IC, IF]])
        self.store = Store(self.store.live)
        for m in (DAILY, BASIS):
            rows = self.store.frame(m, DAY).set_index('wind_code')
            self.assertEqual(rows.at[IF, 'settle'], 4008.)
            self.assertEqual(rows.at[IC, 'settle_request_id'], 'verified')
            self.assertEqual(rows.at[IM, 'settle_request_id'], 'old')
            self.assertTrue(rows.close.eq(99.).all())
        self.assertTrue(rows.basis_points.eq(2.).all())
        first = self.store.frame(DAILY, DAY).set_index('wind_code')
        self.assertEqual(first.at[IF, 'settle_original'], 4008.1818)
        self.assertEqual(first.at[IF, 'settle_original_request_id'], 'old')
        self.assertEqual(first.at[IF, 'settle_verified_next_date'], NEXT)
        self.assertEqual(first.at[IF, 'settle_verified_pre_settle'], 4008.)
        self.assertEqual(self.store.status(DAILY, DAY)['settlement_check']['compared'], 3)
        self.assertEqual(self.store.status(DAILY, NEXT)['settlement_check']['status'], 'awaiting_next_session')
        with patch.object(self.store, 'frame', wraps=self.store.frame) as read:
            self.assertFalse(self.plan())
            self.assertEqual([c.args[1] for c in read.call_args_list], [NEXT])
        self.assertFalse(self.plan(retry=True))

    def test_partial_confirmation_preserves_values_and_only_retries_unresolved(self):
        self.store.put(DAILY, NEXT, self.second, data.TWO)
        self.collect(Quotes({IF: 4008.2, IC: 6000.}))
        self.store = Store(self.store.live)
        self.assertFalse(self.plan())
        self.assertEqual(self.plan(window=LATER+'/before_close'), {DAY: {DAILY: RECHECK}})
        self.assertEqual(self.store.status(DAILY, DAY)['settlement_check']['pending'], [IF])
        for m in (DAILY, BASIS):
            self.assertEqual(self.store.status(m, DAY)['status'], 'deferred')
            row = self.store.frame(m, DAY).set_index('wind_code')
            self.assertEqual(row.at[IF, 'settle'], 4008.1818)
            self.assertEqual(row.at[IC, 'settle'], 6000.)
        api = Quotes({IF: 4008.})
        self.collect(api, retry=True)
        self.assertEqual(api.calls, [[IF]])
        self.assertTrue(all(self.store.status(m, DAY)['status'] == 'complete' for m in (DAILY, BASIS)))
        self.assertFalse(self.plan())
        # A replacement from another terminal invalidates the prior proof.
        self.store.put(DAILY, NEXT, self.second.assign(pre_settle=[4007., 6000., 5100., 3333.]), data.TWO)
        self.collect(Quotes({IF: 4007.}))
        first = self.store.frame(DAILY, DAY).set_index('wind_code')
        self.assertEqual(first.at[IF, 'settle_original'], 4008.1818)
        self.assertEqual(first.at[IF, 'settle'], 4007.)

    def test_no_crossing_missing_days_no_invalid_prices_or_other_modules(self):
        self.days.append(LATER)
        self.store.calendar(self.days)
        self.store.put(DAILY, LATER, self.second.assign(date=LATER), data.TWO)
        self.assertEqual(set(self.plan()), {NEXT})
        self.store.put(DAILY, NEXT, self.second.assign(pre_settle=[0., None, 5100., 1.]), data.TWO)
        self.assertFalse(self.plan(one_day=DAY))
        self.assertFalse(data.plan(self.store, self.days, DAY, [DAILY]))
        self.assertFalse(data.plan(self.store, self.days, DAY, [BASIS], DAY))

    def test_later_source_can_resolve_pending_locally_without_wind(self):
        self.store.put(DAILY, NEXT, self.second, data.TWO)
        self.collect(Quotes({IF: None, IC: None}))
        self.store.put(DAILY, NEXT, self.second.assign(pre_settle=[4008.1818, 6000.03, 5100., 3333.]), data.TWO)
        work = self.plan()
        self.assertEqual(work, {DAY: {DAILY: LOCAL_CHECK}})
        data.run(self.store, None, work, NEXT, window=WINDOW)
        self.assertFalse(self.plan())
        for module in (DAILY, BASIS):
            self.assertEqual(self.store.status(module, DAY)['status'], 'complete')

    def test_matching_new_day_never_queries_wind(self):
        self.store.put(DAILY, NEXT, self.second.assign(pre_settle=[4008.1818, 6000.03, 5100., 3333.]), data.TWO)
        self.assertFalse(self.plan())
        self.assertFalse(self.plan(retry=True))

    def test_wrong_receipt_or_invalid_prices_never_replace_old_settles(self):
        self.store.put(DAILY, NEXT, self.second, data.TWO)
        original = [self.store.path(m, DAY) for m in (DAILY, BASIS)]
        for response in ({'times': [NEXT]}, {'codes': [IF, IC]}, {'error': -40522017},
                         {'data': [[None, 0]]}, {'data': [[True, float('inf')]]}):
            with self.subTest(response=response):
                self.collect(Quotes({IF: 4008., IC: 6000.}, **response), retry=True)
                self.assertEqual([self.store.path(m, DAY) for m in (DAILY, BASIS)], original)
                self.assertFalse(self.plan())

    def test_basis_write_failure_leaves_original_manifest_intact(self):
        self.store.put(DAILY, NEXT, self.second, data.TWO)
        original = self.store.state_file.read_bytes()
        put = self.store.put

        def write(module, *args, **kwargs):
            if module == BASIS:
                raise ValueError('basis write failed')
            return put(module, *args, **kwargs)

        with patch.object(self.store, 'put', side_effect=write), self.assertRaisesRegex(ValueError, 'basis write'):
            self.collect(Quotes({IF: 4008., IC: 6000.}))
        self.assertEqual(self.store.state_file.read_bytes(), original)
