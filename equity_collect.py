"""Dated native requests for the forward A-share collector."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import math
import re

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from equity_margin import expected_codes
from equity_minutes import normalize_positions
from equity_stock_repair import valid_quote, wss_patch
from equity_store import BASE, PACK, read_json
from equity_wind import now
from equity_option_repair import repair_options
from market_build import BLANK, FUT, FUT_FIELDS, INDICES, OPT_FIELDS, STOCK_CORE, STYLE, SID_A
from market_extra import KEYWORDS, chunks, records, srows

INDEX_FIELDS='open,high,low,close,pre_close,volume,amt,pct_chg,turn,swing'
STOCK_FIELDS=STOCK_CORE.split(',')+['mkt_cap_ard']
MARGIN_FIELDS=['mrg_long_bal','mrg_short_bal','mrg_long_amt','mrg_long_repay','mrg_short_vol','mrg_short_vol_repay','margin_saletradingamount','margin_salerepayamount']
ETF_FIELDS=['unit_total','nav','nav_adj','netasset_total','volume','amt','fund_splitratio','close']
ETF_QUOTE_FIELDS = ('close', 'volume', 'amt')
ETF_DISCLOSURE_FIELDS = ('unit_total', 'nav', 'nav_adj', 'netasset_total', 'fund_splitratio')
WSD_BATCH_SIZE = 200


def normalize_whole_fields(row, fields):
    """Remove one floating-point step of noise from whole-unit Wind fields."""
    for field in fields:
        value = row.get(field)
        if not isinstance(value, float) or not math.isfinite(value):
            continue
        nearest = round(value)
        gap = abs(value - nearest)
        if gap <= math.ulp(value) and gap < 0.5:
            row[field] = nearest


def checked(frame):
    if frame.empty:
        return frame
    for field in ('close','open','high','low','settle','spot_close'):
        if field in frame:
            value=pd.to_numeric(frame[field],errors='coerce')
            frame[field]=value.where(value.gt(0))
    for field in ('amt','amount','volume','oi','position'):
        if field in frame:
            value=pd.to_numeric(frame[field],errors='coerce')
            frame[field]=value.where(value.ge(0))
    if {'open','high','low','close'} <= set(frame):
        sample=frame[['open','high','low','close']].dropna()
        if (sample.high.lt(sample[['open','low','close']].max(axis=1))|sample.low.gt(sample[['open','high','close']].min(axis=1))).any():
            raise ValueError('Wind OHLC outside high/low')
    return frame


class Source:
    def __init__(self,api,store,day,asof):
        self.api,self.store,self.d,self.today=api,store,day,asof
        self.directory=None
        self.failures=[]

    def call(self,method,*args):
        raw=self.api.call(method,*args)
        if raw['error']:
            self.failures.append((method,raw['error']))
        return raw

    def daily(self,code,fields,options=BLANK,method='wsd'):
        raw=self.call(method,code,fields,self.d,self.d,options) if method=='wsd' else self.call('edb',code,self.d,self.d,'')
        if method == 'wsd':
            columns = self.dated_wsd(raw, [code], fields.split(','), 1)
            values = {field: col[0] for field, col in zip(raw['fields'], columns)} if columns else {}
            if not any(value is not None for value in values.values()):
                return {}
            return dict(date=self.d, wind_code=code, request_id=raw['id'], fetched_at_bjt=raw['finished'], **values)
        if raw['error'] or raw['codes']!=[code] or len(raw['fields'])!=len(raw['data']):
            return {}
        positions=[i for i,t in enumerate(raw['times']) if str(t)[:10]==self.d]
        if len(positions)!=1:
            return {}
        i=positions[0]
        values={f:col[i] for f,col in zip(raw['fields'],raw['data'])}
        if not any(v is not None for v in values.values()):
            return {}
        return dict(date=self.d,wind_code=code,request_id=raw['id'],fetched_at_bjt=raw['finished'],**values)

    def dated_wsd(self, raw, codes, fields, width):
        if raw['error'] or (not raw['times'] and not any(raw['data'])):
            return []
        data = raw['data']
        if (raw['codes'] != codes or raw['fields'] != fields or len(raw['times']) != 1
                or str(raw['times'][0])[:10] != self.d or len(data) != len(fields)
                or any(not isinstance(col, list) or len(col) != width for col in data)):
            self.failures.append(('wsd', 'source date, code, field or response shape mismatch'))
            return []
        return data

    def daily_quotes(self, requests, previous, fields):
        """Use the cheaper of one code/many fields and one field/many codes."""
        requests = {code: missing for code, missing in sorted(requests.items()) if missing}
        by_field = defaultdict(list)
        for code, missing in requests.items():
            for field in missing:
                by_field[field].append(code)
        batch_calls = sum(math.ceil(len(codes) / WSD_BATCH_SIZE) for codes in by_field.values())
        quotes = {}

        def add(code, field, value, request_id, fetched_at):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                return
            row = quotes.setdefault(code, dict(date=self.d, wind_code=code))
            row[field] = value
            if request_id is not None:
                row[field+'_request_id'] = request_id
                row[field+'_fetched_at_bjt'] = fetched_at
                if (fetched_at or '') >= (row.get('fetched_at_bjt') or ''):
                    row.update(request_id=request_id, fetched_at_bjt=fetched_at)

        if batch_calls < len(requests):
            for field, codes in by_field.items():
                for batch in chunks(codes, WSD_BATCH_SIZE):
                    raw = self.call('wsd', ','.join(batch), field, self.d, self.d, BLANK)
                    columns = self.dated_wsd(raw, batch, [field], len(batch))
                    if columns:
                        for code, value in zip(batch, columns[0]):
                            add(code, field, value, raw['id'], raw['finished'])
        else:
            for code, missing in requests.items():
                row = self.daily(code, ','.join(missing))
                for field in missing:
                    add(code, field, row.get(field), row.get('request_id'), row.get('fetched_at_bjt'))

        # Keep older row-level evidence for retained values without inferring
        # which fields were in that receipt.
        for code, row in quotes.items():
            if code not in previous.index:
                continue
            old = previous.loc[code]
            retained_legacy = any(field not in row and pd.notna(old.get(field))
                                  and pd.isna(old.get(field+'_request_id')) for field in fields)
            if retained_legacy and pd.isna(old.get('legacy_request_id')) and pd.notna(old.get('request_id')):
                row['legacy_request_id'] = old['request_id']
                row['legacy_fetched_at_bjt'] = old.get('fetched_at_bjt')
        return quotes

    def wss(self,codes,fields,options=''):
        items=[]
        for group in chunks(sorted(set(codes)),500):
            if not group:
                continue
            args=f'tradeDate={self.d.replace("-","")};priceAdj=U;cycle=D'+options
            raw=self.call('wss',','.join(group),','.join(fields),args)
            rows=srows(raw)
            for row in rows:
                if row['wind_code'] not in group:
                    raise ValueError('Wrong Wind security in requested cross-section')
                row['date']=self.d
            items.extend(rows)
        return pd.DataFrame(items)

    def directory_for(self,kind,options):
        raw=self.call('wset',kind,options)
        return [dict(row,request_id=raw['id'],fetched_at_bjt=raw['finished']) for row in records(raw)]

    def stock_universe(self):
        rows=self.directory_for('sectorconstituent',f'date={self.d};sectorid={SID_A}')
        codes={r['wind_code'] for r in rows if r.get('wind_code') and (not r.get('date') or str(r['date'])[:10]==self.d)}
        return sorted(codes)

    def missing_daily(self,module,code,fields):
        if not hasattr(self,'previous_values'):self.previous_values={}
        if module not in self.previous_values:
            old=self.store.frame(module,self.d)
            self.previous_values[module]=old.set_index('wind_code') if len(old) else old
        known=self.previous_values[module]
        return [f for f in fields if code not in known.index or f not in known
                or pd.isna(known.at[code,f]) or (f == 'settle' and known.at[code,f] <= 0)]

    def indices(self):
        fields = INDEX_FIELDS.split(',')
        requests = {code: self.missing_daily('index_daily', code, fields) for code in INDICES}
        quotes = self.daily_quotes(requests, self.previous_values['index_daily'], fields)
        return checked(pd.DataFrame(quotes.values()))

    def stock(self):
        old=self.store.frame('stock_daily',self.d)
        codes=self.stock_universe() if old.empty or self.store.status('stock_daily',self.d).get('status')=='partial' else sorted(old.wind_code.unique())
        if not codes:
            return pd.DataFrame()
        targets=codes if old.empty else sorted(set(codes)-set(old.dropna(subset=['pct_chg','amt'],how='all').wind_code))
        main=self.wss(targets,[*STOCK_FIELDS,'indexcode_sw'],';industryType=1')
        if main.empty:
            return main
        main=main.rename(columns={'indexcode_sw':'sw_l1'})
        second=self.wss(targets,['indexcode_sw'],';industryType=2')
        if len(second):
            main=main.merge(second[['wind_code','indexcode_sw','request_id']].rename(columns={'indexcode_sw':'sw_l2','request_id':'sw_l2_request_id'}),how='left',on='wind_code')
        for ix,flag in STYLE.items():
            members=self.directory_for('sectorconstituent',f'date={self.d};windcode={ix}')
            known={r['wind_code'] for r in members if r.get('wind_code') and (not r.get('date') or str(r['date'])[:10]==self.d)}
            main[flag]=main.wind_code.isin(known) if known else None
        main['universe_basis']='Wind逐日成分';main['universe_expected']=len(codes)
        main['universe_count']=len(codes);main['quote_method']='WSS'
        return checked(main)

    def stock_quotes(self,codes,fields):
        quotes=self.wss(codes,fields,';unit=1')
        if quotes.empty:
            return quotes
        quotes=checked(quotes.dropna(subset=fields,how='all').copy())
        for price in ('pre_close','vwap'):
            quotes[price]=quotes[price].where(quotes[price].gt(0))
        quotes['vwap']=quotes.vwap.where(quotes.volume.gt(0))
        return quotes.rename(columns={'request_id':'wss_quote_request_id',
                                      'fetched_at_bjt':'wss_quote_fetched_at_bjt'})

    def sectors(self):
        previous=self.store.history('sector_rotation',self.d,1,['wind_code','level','industry_name'])
        levels={r.wind_code:r.level for r in previous.itertuples()}
        stocks=self.store.frame('stock_daily',self.d)
        if len(stocks):
            for level in (1,2):
                for code in stocks.get('sw_l'+str(level),pd.Series(dtype=str)).dropna().unique():
                    if str(code).endswith('.SI'):levels[code]=level
        raw=self.wss(levels,['close','pct_chg','amt','turn'])
        if len(raw):
            raw=raw[raw[['close','pct_chg','amt','turn']].notna().any(axis=1)].copy()
            raw['level']=raw.wind_code.map(levels)
            raw['industry_name']=raw.wind_code.map(previous.drop_duplicates('wind_code').set_index('wind_code').industry_name)
        return checked(raw)

    def contracts(self):
        if self.directory is not None:return self.directory
        cached=self.store.frame('futures_daily',self.d)
        if len(cached)==16 and cached.groupby('product').wind_code.nunique().eq(4).all():
            self.directory=cached.to_dict('records');return self.directory
        result=[]
        for product,spot in FUT.items():
            rows=self.directory_for('futurecc',f'startdate={self.d};enddate={self.d};wind_code={product}.CFE')
            for row in rows:
                c=row['wind_code']
                listed=str(row['contract_issue_date'])[:10];last=str(row['last_trade_date'])[:10]
                if not re.fullmatch(product+r'\d{4}\.CFE',c) or not listed<=self.d<=last:continue
                delivery=str(row['last_delivery_month'])[:10]
                result.append(dict(date=self.d,wind_code=c,product=product,spot_code=spot,
                    listed_date=listed,last_trade_date=last,delivery_date=delivery,delivery_month=str(row['delivery_month']),
                    contract_type='listed_future',directory_request_id=row['request_id']))
        self.directory=result
        return result

    def futures(self):
        contracts = {row['wind_code']: row for row in self.contracts()}
        if not contracts:
            return pd.DataFrame()
        fields = FUT_FIELDS.split(',')
        requests = {code: self.missing_daily('futures_daily', code, fields) for code in contracts}
        quotes = self.daily_quotes(requests, self.previous_values['futures_daily'], fields)
        items = []
        for code, quote in quotes.items():
            normalize_whole_fields(quote, ('amt',))
            items.append(contracts[code] | quote)
        return checked(pd.DataFrame(items))

    def minutes(self, size, cash=False):
        codes = list(INDICES) if cash else [r['wind_code'] for r in self.contracts()]
        name = ('analysis/index' if cash else 'futures') + f'_intraday_{size}m'
        old = self.store.frame(name, self.d)
        if not cash:
            old = normalize_positions(old)
        bjt = timezone(timedelta(hours=8))
        slots = {f'{self.d}T{minute//60:02d}:{minute%60:02d}:00+08:00'
                 for start in (570, 780) for minute in range(start + size, start + 121, size)}

        def bar_time(stamp):
            try:
                value = datetime.fromisoformat(str(stamp))
            except ValueError:
                return None
            if value.tzinfo is None:
                value = value.replace(tzinfo=bjt)
            return value.astimezone(bjt).isoformat()

        def valid_quantity(value):
            return (isinstance(value, (int, float)) and not isinstance(value, bool)
                    and math.isfinite(value) and value >= 0)

        # Match equivalent time formats, but retain the original stored key for patches.
        known = defaultdict(dict)
        for bar in old.itertuples(index=False):
            stamp = bar_time(bar.timestamp_bjt)
            if stamp not in slots or stamp in known[bar.wind_code]:
                raise ValueError(f'Invalid or duplicate {name} timestamp for {bar.wind_code} {self.d}')
            known[bar.wind_code][stamp] = bar

        items = []
        for code in codes:
            previous = known[code]
            full = len(previous) == len(slots)
            if full and (cash or all(pd.notna(getattr(bar, 'position', None)) for bar in previous.values())):
                continue
            fields = 'open,high,low,close,volume,amt'
            if not cash:
                fields = 'oi' if full else fields + ',oi'
            raw = self.call('wsi', code, fields, self.d + ' 09:30:00', self.d + ' 15:00:00',
                            f'BarSize={size};Fill=Blank')
            if raw['error']:
                continue
            names, columns, stamps = raw['fields'], raw['data'], raw['times']
            if (raw['codes'] != [code] or len(names) != len(columns) or len(set(names)) != len(names)
                    or any(not isinstance(col, list) or len(col) != len(stamps) for col in columns)):
                self.failures.append(('wsi', 'code or response shape mismatch'))
                continue
            seen = set()
            for i, stamp in enumerate(stamps):
                key = bar_time(stamp)
                if key not in slots:
                    continue
                if key in seen:
                    raise ValueError(f'Duplicate WSI timestamp for {code} {key}')
                seen.add(key)
                values = {field: col[i] for field, col in zip(names, columns)}
                if not cash:
                    for field in ('position', 'oi'):
                        if field in values and not valid_quantity(values[field]):
                            values[field] = None
                bar = previous.get(key)
                if bar is not None:
                    if cash or pd.notna(getattr(bar, 'position', None)):
                        continue
                    row = {f: values[f] for f in ('position', 'oi') if f in values}
                    row.update(timestamp_bjt=bar.timestamp_bjt)
                else:
                    if not valid_quantity(values.get('close')) or values['close'] == 0:
                        continue
                    row = dict(values, timestamp_bjt=key, request_id=raw['id'], fetched_at_bjt=raw['finished'])
                    if not cash:
                        row['product'] = code[:2]
                row.update(date=self.d, wind_code=code)
                if not cash:
                    if row.get('position') is not None or row.get('oi') is not None:
                        row.update(position_request_id=raw['id'], position_fetched_at_bjt=raw['finished'])
                    elif bar is not None:
                        continue
                items.append(row)
        result = checked(pd.DataFrame(items))
        return result if cash else normalize_positions(result)

    def members(self):
        prev=self.store.frame('cffex_member_positions',self.d)
        available=set(zip(prev.wind_code,prev.board)) if len(prev) else set()
        result=[]
        for code in [r['wind_code'] for r in self.contracts()]:
            for side in ('long','short'):
                if (code,side) in available:continue
                opts=f'startdate={self.d};enddate={self.d};wind_code={code};order_by={side};ranks=all'
                for row in self.directory_for('futureoir',opts):
                    rank=row.get('ranks')
                    if str(row.get('date',''))[:10]==self.d and rank is not None and 1<=rank<=20:
                        result.append(dict(row,date=self.d,wind_code=code,board=side))
        return pd.DataFrame(result)

    def etfs(self):
        old=self.store.frame('etf_flow',self.d)
        last=self.store.history('etf_flow',self.d,1,['date','wind_code','name','index_code','selection_request_id'])
        lookup=last.drop_duplicates('wind_code').set_index('wind_code')
        if len(last) and last.date.max()[:7]!=self.d[:7] and old.empty:
            # Refresh the monitored sample when Wind discloses an identifiable current ETF directory.
            directory=self.directory_for('sectorconstituent',f'date={self.d};sectorid=a201010b00000000')
            codes={r['wind_code'] for r in directory if 'ETF' in str(r.get('sec_name','')).upper() and str(r['wind_code']).endswith(('.SH','.SZ'))}
            if codes:
                fields=['sec_name','fund_trackindexcode','unit_total','nav']
                details=self.wss(codes,fields)
                if len(details):
                    ranks=details[details.fund_trackindexcode.isin(set(last.index_code))].copy()
                    ranks['estimated_size']=ranks.unit_total*ranks.nav
                    ranks=ranks[ranks.estimated_size.gt(0)].sort_values('estimated_size',ascending=False)
                    groups=[g.head(5) for _,g in ranks.groupby('fund_trackindexcode') if len(g)>=5]
                    if groups:
                        selected=pd.concat(groups).rename(columns={'sec_name':'name','fund_trackindexcode':'index_code','request_id':'selection_request_id'})
                        saved=lookup[~lookup.index_code.isin(selected.index_code)]
                        lookup=pd.concat([saved,selected.set_index('wind_code')[['name','index_code','selection_request_id']]])
        lookup=lookup[['name','index_code','selection_request_id']]
        if len(old):lookup=old.set_index('wind_code')[['name','index_code','selection_request_id']].combine_first(lookup)
        prior = old.set_index('wind_code') if len(old) else old
        confirmed = set()
        if len(old):
            marked = old.get('nav_source_confirmed', pd.Series(False, index=old.index)).eq(True)
            estimated = old.estimated_net_creation_cny.notna()
            confirmed = set(old.loc[(marked | estimated) & old[['unit_total','nav']].notna().all(axis=1), 'wind_code'])
        requests = {}
        for code in lookup.index:
            if code not in prior.index:
                requests[code] = ETF_FIELDS
                continue
            known = prior.loc[code]
            missing = [field for field in ETF_QUOTE_FIELDS if pd.isna(known.get(field))]
            if self.d < self.today and code not in confirmed:
                missing.extend(ETF_DISCLOSURE_FIELDS)
            if missing:
                requests[code] = missing
        self.etf_expected_quotes = len(requests)
        quotes = self.daily_quotes(requests, prior, ETF_FIELDS)
        items = []
        for code, q in quotes.items():
            normalize_whole_fields(q, ('unit_total', 'volume', 'amt'))
            disclosed = code in confirmed or {'nav', 'unit_total'} <= q.keys()
            funding_receipt = q.get('nav_request_id') or q.get('unit_total_request_id')
            if code in prior.index:
                known = prior.loc[code]
                for field in ETF_FIELDS:
                    q.setdefault(field, known.get(field))
            q.update(lookup.loc[code].to_dict())
            if funding_receipt:
                q['funding_request_id'] = funding_receipt
            q['nav_source_confirmed'] = self.d < self.today and disclosed
            items.append(q)
        return checked(pd.DataFrame(items))

    def margin(self):
        old = self.store.frame('margin_financing', self.d)
        totals = old.reindex(columns=['date', 'scope', 'margin_combined_cny'])
        dated = totals.date.eq(self.d) & totals.scope.eq('EDB_M0075992')
        edb_known = any(valid_quote('close', value) for value in totals.loc[dated, 'margin_combined_cny'])
        total = None if edb_known else self.daily('M0075992', 'close', method='edb')
        if total and (total.get('date') != self.d or not valid_quote('close', total.get('close'))):
            total = {}
        # A same-day EDB value can still be the most recent disclosure carried at the requested date.
        if total and self.d == self.today:
            prev = self.store.history('margin_financing', self.d, 1, ['scope', 'margin_combined_edb_raw'])
            last = prev.loc[prev.scope.eq('EDB_M0075992'), 'margin_combined_edb_raw'].dropna()
            if len(last) and total['close'] == last.iloc[-1]:
                total = {}

        coverage = self.store.status('margin_financing', self.d).get('margin_coverage', {})
        stock_sha = self.store.status('stock_daily', self.d).get('sha256')
        if coverage.get('ok') is True and stock_sha and coverage.get('stock_sha256') == stock_sha:
            return pd.DataFrame(), total
        stocks = self.store.frame('stock_daily', self.d)
        if stocks.empty:
            return pd.DataFrame(), total
        known = stocks.set_index('wind_code').reindex(columns=MARGIN_FIELDS)
        # Discover the full universe once. Later runs target only unresolved
        # balances in the expected universe, preserving previously observed cells.
        if known.notna().any().any():
            expected = expected_codes(self.store, self.d, stocks)
            known = known.loc[known.index.isin(expected) & known.mrg_long_bal.isna()]
        gaps = {field: known.index[known[field].isna()].tolist() for field in MARGIN_FIELDS}
        patch = wss_patch(self, gaps)
        if len(patch):
            # All fields for one security share a single WSS receipt.
            stamps = patch.filter(regex='_fetched_at_bjt$')
            patch['margin_fetched_at_bjt'] = stamps.bfill(axis=1).iloc[:, 0]
        return patch, total

    def options(self):
        under=read_json(PACK/'process'/'option_underlyings.json',[])
        old=self.store.frame('options_surface',self.d)
        # A dated chain can already have every contract and still lack its risk fields.
        checked_at = self.store.status('options_surface', self.d).get('untraded_close_checked_bjt')
        self.confirm_closes = bool(len(old) and self.d < self.today and not checked_at)
        patch = repair_options(self, old, confirm_closes=self.confirm_closes)
        self.option_scopes = set(old.underlying.dropna()) if len(old) else set()
        result=[]
        for u in under:
            if u in self.option_scopes:
                continue
            chain=self.directory_for('optionchain',f'date={self.d};us_code={u};option_var=all;call_put=all')
            meta={}
            for row in chain:
                if row.get('us_code')!=u or not str(row['first_tradedate'])[:10]<=self.d<=str(row['last_tradedate'])[:10]:continue
                code=row['option_code']
                meta[code]=dict(row,date=self.d,wind_code=code,underlying=u,expiry=str(row['last_tradedate'])[:10],
                    directory_source_date=self.d,directory_basis='Wind当日目录',directory_request_id=row['request_id'],
                    directory_fetched_at_bjt=row['fetched_at_bjt'])
            if not meta:continue
            self.option_scopes.add(u)
            new=set(meta)
            quotes=self.wss(new,OPT_FIELDS.split(','))
            q=quotes.set_index('wind_code').to_dict('index') if len(quotes) else {}
            spot=self.daily(u,'close').get('close')
            for c in new:
                row=meta[c].copy();row.pop('request_id',None);row.pop('fetched_at_bjt',None)
                result.append(row|q.get(c,{})|dict(quote_method='WSS',spot_close=spot))
            if not spot:continue
            exp=min(row['expiry'] for row in meta.values())
            near=pd.DataFrame([r for r in meta.values() if r['expiry']==exp])
            near=near[near.multiplier.eq(near.multiplier.mode().iloc[0])]
            pairs=near.groupby('strike_price').call_put.nunique()
            if not pairs.eq(2).any():continue
            strike=min(pairs[pairs.eq(2)].index,key=lambda k:abs(k-spot))
            book_codes=set(near[near.strike_price.eq(strike)].wind_code)&new
            for c in book_codes:
                raw=self.call('wst',c,'bid1,ask1,bsize1,asize1',self.d+' 14:59:00',self.d+' 15:00:00','')
                if raw['error'] or raw['codes']!=[c] or not raw['times']:continue
                t=str(raw['times'][-1])
                if t[:10]!=self.d or not '14:59:00'<=t[11:19]<='15:00:00':continue
                book=dict(zip(raw['fields'],[col[-1] for col in raw['data']]))
                bid,ask=book.get('bid1'),book.get('ask1')
                if not (bid and ask and 0<bid<=ask and (book.get('bsize1') or 0)>0 and (book.get('asize1') or 0)>0):continue
                next(row for row in reversed(result) if row['wind_code']==c).update(bid1=bid,ask1=ask,book_timestamp_bjt=t[:19]+'+08:00',book_request_id=raw['id'])
        return pd.concat([patch, checked(pd.DataFrame(result))], ignore_index=True)

    def cross(self):
        reference=pq.ParquetFile(BASE/'reference/cross_asset_units/part-00000.parquet').read().to_pandas()
        latest=self.store.frame('cross_asset',self.d)
        seen=set(latest.dropna(subset=['close']).wind_code) if len(latest) else set()
        history=self.store.history('cross_asset',self.d,40,['wind_code','asset_type','asof_alignment','endpoint','calendar'])
        meta=history.drop_duplicates('wind_code',keep='last').set_index('wind_code')
        result=[]
        for r in reference.itertuples():
            code=r.wind_code
            if code in seen:continue
            if code=='USDCNY.FX':continue  # supplier stopped updating this instrument in February 2025
            if code not in meta.index:continue
            m=meta.loc[code]
            if self.d==self.today and m.asof_alignment=='next_A_session':continue
            opt=BLANK if str(r.calendar) in ('EDB source dates','Wind Shanghai calendar') else BLANK+';TradingCalendar='+str(r.calendar)
            if m.endpoint!='edb':
                cal='' if str(r.calendar)=='Wind Shanghai calendar' else 'TradingCalendar='+str(r.calendar)
                dates=self.call('tdays',self.d,self.d,cal)
                if dates['error'] or not dates['data'] or self.d not in [str(v)[:10] for v in dates['data'][0]]:continue
            q=self.daily(code,'close',opt,m.endpoint)
            if q and q.get('close') is not None:result.append(q|m.to_dict()|dict(asset_name=r.name))
        return pd.DataFrame(result)

    def news(self):
        rows=[]
        self.news_denied=False
        tail=self.d+' 23:59:59' if self.d<self.today else now()[:19].replace('T',' ')
        for word in KEYWORDS:
            raw=self.call('wnd','000300.SH',self.d+' 00:00:00',tail,'keyword='+word)
            if raw['error']==-40522015:self.news_denied=True;break
            if raw['error']:continue
            for r in records(raw):
                title=next((r[k] for k in ('title','news_title','headline','info_title') if r.get(k)),None)
                stamp=next((str(r[k]) for k in ('publishdate','publishtime','news_time','time','datetime','publish_time','published_at','date') if r.get(k)),None)
                if not title or not stamp or stamp[:10]!=self.d:continue
                import hashlib
                key=r.get('news_id') or hashlib.sha256((stamp+str(title)).encode()).hexdigest()
                rows.append(dict(wind_news_id=str(key),published_at_bjt=stamp,original_title=title,publisher=r.get('publisher'),original_source=r.get('source'),summary=r.get('summary') or r.get('content'),request_id=raw['id'],fetched_at_bjt=raw['finished']))
        return pd.DataFrame(rows).drop_duplicates('wind_news_id') if rows else pd.DataFrame()
