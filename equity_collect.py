"""Dated native requests for the forward A-share collector."""
from datetime import date, timedelta
import math
import re

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from equity_store import BASE, PACK, read_json
from equity_wind import now
from market_build import BLANK, FUT, FUT_FIELDS, INDICES, OPT_FIELDS, STOCK_CORE, STYLE, SID_A
from market_extra import KEYWORDS, chunks, records, srows

INDEX_FIELDS='open,high,low,close,pre_close,volume,amt,pct_chg,turn,swing'
STOCK_FIELDS=STOCK_CORE.split(',')+['mkt_cap_ard']
MARGIN_FIELDS=['mrg_long_bal','mrg_short_bal','mrg_long_amt','mrg_long_repay','mrg_short_vol','mrg_short_vol_repay','margin_saletradingamount','margin_salerepayamount']
ETF_FIELDS=['unit_total','nav','nav_adj','netasset_total','volume','amt','fund_splitratio','close']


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
        return [f for f in fields if code not in known.index or f not in known or pd.isna(known.at[code,f])]

    def indices(self):
        items=[]
        for c in INDICES:
            fields=self.missing_daily('index_daily',c,INDEX_FIELDS.split(','))
            if fields and (q:=self.daily(c,','.join(fields))):items.append(q)
        return checked(pd.DataFrame(items))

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
        items=[]
        for c in self.contracts():
            fields=self.missing_daily('futures_daily',c['wind_code'],FUT_FIELDS.split(','))
            q=self.daily(c['wind_code'],','.join(fields)) if fields else {}
            if q:items.append(dict(c)|q)
        return checked(pd.DataFrame(items))

    def minutes(self,size,cash=False):
        codes=list(INDICES) if cash else [r['wind_code'] for r in self.contracts()]
        name=('analysis/index' if cash else 'futures')+'_intraday_'+str(size)+'m'
        old=self.store.frame(name,self.d)
        known=old.groupby('wind_code').size().to_dict() if len(old) else {}
        items=[]
        for code in codes:
            if known.get(code,0)>=240//size:continue
            fields='open,high,low,close,volume,amt'+('' if cash else ',oi')
            raw=self.call('wsi',code,fields,self.d+' 09:30:00',self.d+' 15:00:00',f'BarSize={size};Fill=Blank')
            if raw['error'] or raw['codes']!=[code] or len(raw['fields'])!=len(raw['data']):continue
            for i,stamp in enumerate(raw['times']):
                t=str(stamp);hour=int(t[11:13])*60+int(t[14:16])
                if t[:10]!=self.d or not (570<hour<=690 or 780<hour<=900) or (hour-570 if hour<=690 else hour-780)%size:continue
                row={f:col[i] for f,col in zip(raw['fields'],raw['data'])}
                if not row.get('close'):continue
                row.update(date=self.d,wind_code=code,timestamp_bjt=t[:19]+'+08:00',request_id=raw['id'],fetched_at_bjt=raw['finished'])
                if not cash:row['product']=code[:2]
                items.append(row)
        return checked(pd.DataFrame(items))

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
        if self.d==self.today and len(old) and old[['close','volume','amt']].notna().all().all():
            return pd.DataFrame()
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
        items=[]
        for code,meta in lookup.iterrows():
            if len(old) and code in set(old.dropna(subset=['estimated_net_creation_cny']).wind_code):continue
            fields=ETF_FIELDS if old.empty or code not in set(old.wind_code) else ETF_FIELDS[:4]+['fund_splitratio']
            q=self.daily(code,','.join(fields))
            if not q:continue
            # Wind can return integer share counts one floating-point step from the whole share.
            for field in ('unit_total','volume'):
                value=q.get(field)
                if isinstance(value,float) and abs(value-round(value))<=math.ulp(value):
                    q[field]=round(value)
            q.update(meta.to_dict());q['funding_request_id']=q['request_id']
            q['nav_source_confirmed']=self.d<self.today
            items.append(q)
        return checked(pd.DataFrame(items))

    def margin(self):
        stocks=self.store.frame('stock_daily',self.d)
        old=self.store.frame('margin_financing',self.d)
        edb_known=len(old) and 'margin_combined_cny' in old and old.loc[old.scope.eq('EDB_M0075992'),'margin_combined_cny'].notna().any()
        total=None if edb_known else self.daily('M0075992','close',method='edb')
        # A same-day EDB value can still be the most recent disclosure carried at the requested date.
        if total and self.d==self.today:
            prev=self.store.history('margin_financing',self.d,1,['scope','margin_combined_edb_raw'])
            last=prev.loc[prev.scope.eq('EDB_M0075992'),'margin_combined_edb_raw'].dropna()
            if len(last) and total.get('close')==last.iloc[-1]:total={}
        if stocks.empty:return pd.DataFrame(),total
        fields=[c for c in MARGIN_FIELDS if c in stocks]
        # Balances and transactions can legitimately be blank for non-marginable names.
        # Retry missing eligible securities only where a prior dated balance exists.
        older=self.store.history('stock_daily',self.d,1,['wind_code','mrg_long_bal'])
        eligible=set(older.dropna(subset=['mrg_long_bal']).wind_code) if len(older) else set()
        missing=stocks.wind_code if not fields or not stocks[fields].notna().any().any() else stocks[stocks.wind_code.isin(eligible)&stocks.mrg_long_bal.isna()].wind_code
        extra=self.wss(missing,MARGIN_FIELDS)
        if len(extra):
            for field in MARGIN_FIELDS:extra[field+'_request_id']=extra.request_id.where(extra[field].notna())
            extra=extra.drop(columns=['request_id','fetched_at_bjt']).assign(margin_fetched_at_bjt=now())
        return extra,total

    def options(self):
        under=read_json(PACK/'process'/'option_underlyings.json',[])
        old=self.store.frame('options_surface',self.d)
        filled=set(old.dropna(subset=['close','oi'],how='all').wind_code) if len(old) else set()
        result=[]
        self.option_scopes=set()
        for u in under:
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
            new=set(meta)-filled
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
        return checked(pd.DataFrame(result))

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
