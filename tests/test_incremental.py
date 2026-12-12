"""Replay a real archived session through the normal module dispatch, entirely offline."""
import tempfile
import unittest
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pandas as pd

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import data
from equity_collect import BLANK, ETF_FIELDS, FUT_FIELDS, Source, INDEX_FIELDS, INDICES, MARGIN_FIELDS
from equity_store import Store
from equity_timing import RunTiming
from equity_wind import Wind


class Session:
    def __init__(self,store,reference,day):
        self.store,self.reference,self.d,self.today=store,reference,day,'2026-12-01'
        self.failures=[];self.news_denied=True
        self.option_scopes=set(self.get('options_surface').underlying)
    def get(self,name):return self.reference.frame(name,self.d)
    def indices(self):return self.get('index_daily')[['date','wind_code',*INDEX_FIELDS.split(','),'fetched_at_bjt','request_id']]
    def stock(self):
        frame=self.get('stock_daily').copy()
        frame['universe_expected']=len(frame)
        return frame
    def sectors(self):return self.get('sector_rotation')[['date','wind_code','close','pct_chg','amt','turn','level','industry_name','request_id','fetched_at_bjt']]
    def futures(self):return self.get('futures_daily').drop(columns=['oi_change','dte_calendar','maturity_slot','price_oi_quadrant','volume_change'])
    def contracts(self):return self.get('futures_daily').to_dict('records')
    def members(self):return self.get('cffex_member_positions')
    def minutes(self,size,cash):return self.get(('analysis/index' if cash else 'futures')+'_intraday_'+str(size)+'m')
    def etfs(self):return self.get('etf_flow').assign(nav_source_confirmed=True)
    def margin(self):
        a=self.get('margin_financing');edb=a[a.scope.eq('EDB_M0075992')].iloc[0]
        return pd.DataFrame(),dict(close=edb.margin_combined_edb_raw,request_id=edb.request_id,fetched_at_bjt=edb.latest_fetch_bjt)
    def options(self):return self.get('options_surface')
    def cross(self):return self.get('cross_asset')
    def news(self):return pd.DataFrame()


class DailyResponses:
    def __init__(self, values, mutate=None):
        self.values = values
        self.mutate = mutate
        self.calls = []

    def call(self, method, codes, fields, start, end, options):
        assert method == 'wsd' and start == end and options == BLANK
        self.calls.append((codes.split(','), fields.split(',')))
        codes, fields = self.calls[-1]
        assert len(codes) == 1 or len(fields) == 1
        response = dict(error=0, codes=codes, fields=fields, times=[start+'T00:00:00'],
                        data=[[self.values(code, field) for code in codes] for field in fields],
                        id=f'wsd-{len(self.calls)}', finished=start+'T17:01:00+08:00')
        return self.mutate(response) if self.mutate else response


class Incremental(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        baseline_dir = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.ref = Store(baseline_dir)

    def test_member_rankings_skip_unranked_totals(self):
        day = '2026-12-02'
        src = Source(None, self.ref, day, day)
        rows = [dict(date=day, ranks=rank) for rank in (None, 1, 20, 21)]
        with patch.object(src, 'contracts', return_value=[{'wind_code':'IC2612.CFE'}]), \
             patch.object(src, 'directory_for', return_value=rows):
            members = src.members()
        self.assertEqual(list(zip(members.board, members.ranks)),
                         [('long', 1), ('long', 20), ('short', 1), ('short', 20)])

    def test_etf_native_share_and_turnover_precision(self):
        day = '2026-12-02'
        def value(code, field):
            units = 123.25 if code == '510300.SH' else 3534425606.0000005
            return {'unit_total': units, 'volume': 7863306015.000001,
                    'amt': 1048686651.0000001, 'nav': 1.237}.get(field)

        api = DailyResponses(value)
        etfs = Source(api, self.ref, day, day).etfs().set_index('wind_code')
        self.assertEqual(len(etfs), 35)
        self.assertEqual(len(api.calls), len(ETF_FIELDS))
        self.assertEqual(etfs.at['159845.SZ', 'unit_total'], 3534425606)
        self.assertEqual(etfs.at['510300.SH', 'unit_total'], 123.25)
        self.assertTrue(etfs.volume.eq(7863306015).all())
        self.assertTrue(etfs.amt.eq(1048686651).all())
        self.assertTrue(etfs.nav.eq(1.237).all())
        self.assertTrue(etfs.amt_request_id.eq('wsd-6').all())
        self.assertTrue(etfs.nav_source_confirmed.eq(False).all())

    def test_futures_native_turnover_precision(self):
        day = '2026-12-03'
        src = Source(None, self.ref, day, day)
        amounts = {'IF2612.CFE': 63624277980.00001, 'IM2612.CFE': 123.25}
        contracts = [{'wind_code': code} for code in amounts]

        def quote(code, fields):
            return dict(date=day, wind_code=code, amt=amounts[code], close=4500.2)

        with patch.object(src, 'contracts', return_value=contracts), \
             patch.object(src, 'daily', side_effect=quote):
            futures = src.futures().set_index('wind_code')
        self.assertEqual(futures.at['IF2612.CFE', 'amt'], 63624277980)
        self.assertEqual(futures.at['IM2612.CFE', 'amt'], 123.25)
        self.assertTrue(futures.close.eq(4500.2).all())

    def test_etf_repairs_missing_turnover_without_refetching_confirmed_nav(self):
        day = '2026-12-03'
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            old = self.ref.frame('etf_flow', '2026-12-01').assign(
                date=day, nav_source_confirmed=True, request_id='previous')
            code = '510300.SH'
            old.loc[old.wind_code.eq(code), 'amt'] = None
            store.put('etf_flow', day, old, data.TWO, status='partial')
            api = DailyResponses(lambda code, field: 1048686651.0000001)
            quote = Source(api, store, day, '2026-12-04').etfs().set_index('wind_code')
            self.assertEqual(api.calls, [([code], ['amt'])])
            self.assertEqual(quote.at[code,'amt'], 1048686651)
            self.assertEqual(quote.at[code,'legacy_request_id'], 'previous')
            self.assertEqual(quote.at[code,'nav'], old.loc[old.wind_code.eq(code), 'nav'].item())
            self.assertTrue(quote.at[code,'nav_source_confirmed'])

    def test_futures_batches_only_missing_cells_and_keeps_previous_lineage(self):
        day = '2026-12-03'
        codes = [f'IF{delivery}.CFE' for delivery in (2612, 2701, 2703, 2706)]
        fields = FUT_FIELDS.split(',')
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            old = pd.DataFrame([
                dict(date=day, wind_code=code, request_id='original-'+code, **dict.fromkeys(fields, 100))
                for code in codes
            ])
            old['settle'] = None
            old.loc[old.wind_code.ne(codes[0]), 'oi'] = None
            store.put('futures_daily', day, old, data.TWO, status='partial')
            api = DailyResponses(lambda code, field: None if code == codes[-1] and field == 'oi' else 99)
            src = Source(api, store, day, day)
            with patch.object(src, 'contracts', return_value=[{'wind_code': code} for code in codes]):
                fetched = src.futures()
            self.assertEqual(api.calls, [(codes, ['settle']), (codes[1:], ['oi'])])
            combined = data.append(old, fetched, data.TWO).set_index('wind_code')
            self.assertEqual(combined.at[codes[0], 'oi'], 100)
            self.assertTrue(pd.isna(combined.at[codes[-1], 'oi']))
            self.assertEqual(combined.at[codes[-1], 'legacy_request_id'], 'original-'+codes[-1])
            self.assertEqual(combined.at[codes[1], 'settle_request_id'], 'wsd-1')
            self.assertEqual(combined.at[codes[1], 'oi_request_id'], 'wsd-2')

    def test_seven_indices_keep_the_cheaper_single_code_requests(self):
        day = '2026-12-03'
        with tempfile.TemporaryDirectory() as folder:
            api = DailyResponses(lambda code, field: 100)
            rows = Source(api, Store(folder), day, day).indices()
            self.assertEqual(set(rows.wind_code), set(INDICES))
            self.assertEqual(len(api.calls), len(INDICES))
            self.assertTrue(all(len(codes) == 1 and fields == INDEX_FIELDS.split(',') for codes, fields in api.calls))

    def test_wrong_batch_axis_or_shape_does_not_discard_other_observations(self):
        day = '2026-12-03'
        codes = list(INDICES)
        invalid = [
            {'times': ['2026-12-02T00:00:00']},
            {'codes': [codes[0]] * len(codes)},
            {'fields': ['high']},
            {'data': [[1, 2]]},
            {'error': -40522015},
        ]
        for override in invalid:
            with self.subTest(override=override):
                def response(raw):
                    return raw | override if raw['fields'] == ['open'] else raw

                api = DailyResponses(lambda code, field: 100, response)
                src = Source(api, self.ref, day, day)
                rows = src.daily_quotes(dict.fromkeys(codes, ['open','close']), pd.DataFrame(), ['open','close'])
                self.assertEqual(len(api.calls), 2)
                self.assertEqual(set(rows), set(codes))
                self.assertTrue(all(row.get('open') is None and row['close'] == 100 for row in rows.values()))
                self.assertEqual(len(src.failures), 1)

    def test_wind_timing_counts_sdk_attempts_cache_hits_and_suppression(self):
        with tempfile.TemporaryDirectory() as folder:
            day = '2026-12-03'
            api = Wind.__new__(Wind)
            api.cache, api.cached, api.denied, api.timing = Path(folder), {}, {}, RunTiming()
            def response(error):
                return SimpleNamespace(ErrorCode=error, Fields=['CLOSE'], Codes=['000300.SH'],
                                       Times=[day], Data=[[100]])

            api.w = SimpleNamespace(wsd=Mock(side_effect=[response(-40520008), response(0)]),
                                    wss=Mock(return_value=response(-40522017)))
            with patch('equity_wind.time.sleep'):
                args = ('000300.SH', 'close', day, day, BLANK)
                first = api.call('wsd', *args)
                self.assertEqual(first['error'], 0)
                self.assertIs(api.call('wsd', *args), first)
                api.call('wss', '000300.SH', 'close', '')
                api.call('wss', '000852.SH', 'close', '')
            self.assertEqual(api.w.wsd.call_count, 2)
            self.assertEqual(api.w.wss.call_count, 1)
            self.assertEqual(api.timing.wind['wsd']['sdk_calls'], 2)
            self.assertEqual(api.timing.wind['wsd']['cache_hits'], 1)
            self.assertEqual(api.timing.wind['wss']['suppressed'], 1)
            self.assertEqual(len(list(api.cache.glob('*.json.gz'))), 3)

    def test_inherited_stock_fields_only_fetch_unchecked_securities(self):
        day = '2026-12-02'
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            original = pd.DataFrame([
                dict(date=day,wind_code='000001.SZ',close=12.0,universe_expected=2,
                     volume=2000.0,wss_quote_request_id='previous'),
                dict(date=day,wind_code='000002.SZ',close=10.0,universe_expected=2),
            ])
            store.put('stock_daily',day,original,['date','wind_code'])
            src = Source(None,store,day,day)
            fields = store.meta['modules']['stock_daily']['wss_quote_extension']['fields']
            def quotes(codes,requested,options):
                self.assertEqual(list(codes),['000002.SZ'])
                self.assertEqual(requested,fields)
                self.assertEqual(options,';unit=1')
                return pd.DataFrame([dict(date=day,wind_code='000002.SZ',open=10.0,
                    pre_close=10.0,vwap=0.0,volume=0.0,turn=0.0,request_id='new',
                    fetched_at_bjt='2026-12-02T16:00:00+08:00')])
            self.assertIn('stock_daily',data.plan(store,[day],day,['stock_daily'])[day])
            with patch.object(src,'stock',side_effect=AssertionError('core already present')), \
                 patch.object(src,'wss',side_effect=quotes):
                data.run_module('stock_daily',src)
            final = store.frame('stock_daily',day).set_index('wind_code')
            self.assertEqual(final.at['000001.SZ','wss_quote_request_id'],'previous')
            self.assertEqual(final.at['000002.SZ','close'],10.0)
            self.assertTrue(pd.isna(final.at['000002.SZ','vwap']))
            self.assertEqual(final.at['000002.SZ','wss_quote_request_id'],'new')
            self.assertFalse(data.plan(store,[day],day,['stock_daily']))

    def test_replay_and_missing_only(self):
        d='2026-11-30'
        with tempfile.TemporaryDirectory() as temp:
            store=Store(temp);source=Session(store,self.ref,d)
            for name in data.MODS:store.base.pop((name,d),None)
            for name in data.MODS:
                with self.subTest(name=name):
                    data.run_module(name,source)
                    if name!='policy_news':
                        self.assertEqual(len(store.frame(name,d)),len(self.ref.frame(name,d)),name)
            for mod,keys,field in [
                ('index_daily',['wind_code'],'ma_55'),('index_daily',['wind_code'],'atr_14_sma'),
                ('futures_daily',['wind_code'],'oi_change'),('futures_basis_spread',['wind_code'],'basis_points'),
                ('market_breadth',['scope'],'down_count'),('sector_rotation',['wind_code'],'strength_rank'),
                ('etf_flow',['wind_code'],'estimated_net_creation_cny'),('margin_financing',['scope'],'mrg_long_bal'),
                ('options_surface',['wind_code'],'iv_pct'),('cffex_member_positions',['wind_code','board','ranks'],'matched_member_net_oi')]:
                with self.subTest(field=field):
                    got=store.frame(mod,d).set_index(keys)[field].sort_index()
                    expected=self.ref.frame(mod,d).set_index(keys)[field].sort_index()
                    common=expected.dropna().index
                    self.assertTrue(len(common)>0,field)
                    np.testing.assert_allclose(got.reindex(common).astype(float),expected.loc[common].astype(float),rtol=2e-8,atol=1e-5)
            self.assertFalse(data.plan(store,[d],d,only=['index_daily'],one_day=d))
            self.assertEqual(data.plan(store,[d],d,only=['policy_news'],one_day=d)[d]['policy_news'],'unavailable')
            data.features.aligned_cross(store,d)
            data.features.style(store,d)
            data.features.matured_labels(store,d)
            risk='analysis/cross_asset_risk_appetite'
            self.assertAlmostEqual(store.frame(risk,d).iloc[0]['risk_appetite_equal_weight_z'],
                                   self.ref.frame(risk,d).iloc[0]['risk_appetite_equal_weight_z'],places=6)
            h='analysis/index_forward_labels'
            ended=store.frame(h,'2026-11-27')
            self.assertTrue(ended.target_end_1d.eq(d).all())
            before=store.frame('stock_daily',d);code=before.wind_code.iloc[0]
            value=before.loc[before.wind_code.eq(code),'close'].iloc[0]
            store.put('stock_daily',d,pd.DataFrame([dict(date=d,wind_code=code,mrg_long_bal=123.)]),data.TWO)
            after=store.frame('stock_daily',d).set_index('wind_code')
            self.assertEqual(after.at[code,'close'],value)
            self.assertEqual(after.at[code,'mrg_long_bal'],123.)
            data.validate(store)

    def test_source_date_and_cached_fields(self):
        class WrongDate:
            def call(self,*args):
                return dict(error=0,codes=['000300.SH'],fields=['close'],times=['2026-11-27T00:00:00'],data=[[123]],id='test',finished=None)
        src=Source(WrongDate(),self.ref,'2026-11-30','2026-12-01')
        self.assertEqual(src.daily('000300.SH','close'),{})
        self.assertEqual(src.missing_daily('index_daily','000300.SH',INDEX_FIELDS.split(',')),[])
        work = data.plan(self.ref,[self.ref.cutoff],self.ref.cutoff)[self.ref.cutoff]
        self.assertEqual(set(work), data.LATE | {'sector_rotation'})
        self.assertIn('turn(155)', work['sector_rotation'])


if __name__=='__main__':unittest.main()
