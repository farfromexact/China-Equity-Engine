"""Locally calculated research columns. Rolling inputs come from the verified Parquet store."""
import numpy as np
import pandas as pd
from equity_collect import FUT, INDICES, MARGIN_FIELDS, STYLE
from equity_margin import coverage_metadata, expected_codes, reference_day, scope_coverage
from market_build import draw
from equity_build import breadth_row


def div(a,b):
    return a/b.where(b.ne(0))


def idx_daily(store,d,new):
    cols=['date','wind_code','close','high','low','pre_close']
    prior=store.history('index_daily',d,300,cols)
    result=[]
    for code,g in new.groupby('wind_code'):
        h=pd.concat([prior[prior.wind_code.eq(code)],g],ignore_index=True).sort_values('date')
        c=h.close
        for n in (1,3,5,10,20,60,120):h[f'ret_{n}d_pct']=c.pct_change(n,fill_method=None)*100
        for n in (5,10,20,55,100,255):h[f'ma_{n}']=c.rolling(n).mean()
        previous=store.frame('index_daily',prior.date.max()) if len(prior) else pd.DataFrame()
        last=previous[previous.wind_code.eq(code)] if len(previous) else previous
        for n in (5,20,60):
            field=f'ema_{n}'
            seed=last[field].iloc[-1] if len(last) and field in last else np.nan
            h[field]=c.ewm(span=n,adjust=False,min_periods=n).mean()
            if pd.notna(seed) and pd.notna(c.iloc[-1]):h.loc[h.index[-1],field]=seed+(2/(n+1))*(c.iloc[-1]-seed)
        tr=pd.concat([h.high-h.low,(h.high-h.pre_close).abs(),(h.low-h.pre_close).abs()],axis=1).max(axis=1,skipna=False)
        h['atr_14_sma']=tr.rolling(14).mean()
        for n in (20,60):
            h[f'rv_{n}d_pct']=np.log(c/c.shift()).rolling(n).std()*np.sqrt(252)*100
            h[f'max_drawdown_{n}d_pct']=c.rolling(n).apply(draw,raw=True)
        h['name']=INDICES[code];result.append(h[h.date.eq(d)])
    frame=pd.concat(result,ignore_index=True)
    bench=frame[frame.wind_code.eq('000300.SH')]
    for n in (1,3,5,10,20,60,120):
        c=f'ret_{n}d_pct';frame[f'excess_{n}d_pp']=frame[c]-(bench[c].iloc[0] if len(bench) else np.nan)
    return frame


def stock_groups(stocks):
    sets={'ALL_A':stocks}
    for k,col in STYLE.items():
        if col in stocks and stocks[col].eq(True).any():sets[k]=stocks[stocks[col].eq(True)]
    if 'mkt_cap_ard' in stocks:
        cap=stocks.mkt_cap_ard.dropna()
        if cap.gt(0).sum()>=1300:
            sets['CAP_TOP300']=stocks.loc[cap[cap>0].nlargest(300).index]
            sets['CAP_BOTTOM1000']=stocks.loc[cap[cap>0].nsmallest(1000).index]
    return sets


def breadth(store,d,stocks):
    f=stocks.set_index('wind_code',drop=False).copy()
    if 'maxupordown' not in f:f['maxupordown']=np.nan
    cols=['date','wind_code','amt','pct_chg','high','low','close','adjfactor','trade_status']
    h=pd.concat([store.history('stock_daily',d,59,cols),stocks.reindex(columns=cols)],ignore_index=True)
    status=h.trade_status.fillna('').astype(str)
    tradable=h.amt.gt(0)&~status.str.contains('停牌|暂停|退市整理期停')
    h['gross']=(1+h.pct_chg/100).where(tradable & h.pct_chg.gt(-100))
    for c in ('close','high','low'):h[c]=(h[c]*h.adjfactor).where(tradable & h[c].gt(0)&h.adjfactor.gt(0))
    f['active']=f.amt.gt(0)&~f.trade_status.fillna('').astype(str).str.contains('停牌|暂停|退市整理期停')
    panels={c:h.pivot(index='date',columns='wind_code',values=c).reindex(columns=f.index) for c in ('gross','close','high','low')}
    for n in (20,60):
        w={k:v.tail(n) for k,v in panels.items()}
        for k in ('high','low','close','gross'):w[k]=w[k].loc[:,w[k].count().eq(n)]
        for key,extreme in [('high','max'),('low','min')]:
            z=w[key];v=z.iloc[-1].eq(getattr(z,extreme)()).astype(float)
            f['new_'+key+'_'+str(n)]=v.reindex(f.index)
        direct=w['close'];chain=w['gross'].cumprod()
        chain=chain[chain.columns.difference(direct.columns)]
        levels=pd.concat([direct,chain],axis=1)
        f[f'above_ma_{n}']=levels.iloc[-1].gt(levels.mean()).astype(float).reindex(f.index)
        f[f'ma_return_method_{n}']=f.index.isin(chain.columns)
        for key,extreme in [('high','max'),('low','min')]:
            f[f'closing_{key}_{n}']=pd.Series(np.isclose(levels.iloc[-1],getattr(levels,extreme)(),rtol=1e-10,atol=1e-13),index=levels.columns).astype(float).reindex(f.index)
    idx=store.frame('index_daily',d)
    bench=idx.set_index('wind_code').ret_1d_pct.to_dict() if len(idx) else {}
    result=[]
    for key,group in stock_groups(f).items():
        row=breadth_row(group,d,key)
        for field in ('mkt_cap_ard_fetched_at_bjt', 'maxupordown_fetched_at_bjt'):
            if field in group:
                times = group[field].dropna()
                if len(times):
                    original = row['latest_fetch_bjt']
                    row['latest_fetch_bjt'] = max(original, times.max()) if pd.notna(original) else times.max()
        cash='000300.SH' if key in ('ALL_A','CAP_TOP300') else '000852.SH' if key=='CAP_BOTTOM1000' else key
        row['benchmark_code']=cash;row['index_1d_return_pct']=bench.get(cash,np.nan)
        row['breadth_minus_index_pp']=row['median_return_pct']-row['index_1d_return_pct']
        row['index_up_majority_down']=int(row['index_1d_return_pct']>0 and row['down_count']>row['return_count']/2) if row['return_count'] and pd.notna(row['index_1d_return_pct']) else np.nan
        row['universe_basis']=('Wind逐日成分' if key=='ALL_A' else '当日Wind总市值分组' if key.startswith('CAP_') else 'Wind逐日指数成分')
        row['quote_method']='WSS';row['activity_basis']='交易状态与正成交额'
        row['universe_expected']=group.universe_expected.max() if key=='ALL_A' else len(group)
        row['complete_membership']=len(group)==row['universe_expected']
        result.append(row)
    out=pd.DataFrame(result);rates=out.set_index('scope').up_pct
    out['cap_large_minus_small_up_share_pp']=rates.get('CAP_TOP300',np.nan)-rates.get('CAP_BOTTOM1000',np.nan)
    out['csi300_minus1000_up_share_pp']=rates.get('000300.SH',np.nan)-rates.get('000852.SH',np.nan)
    return breadth_rolling(store, d, out)


def breadth_rolling(store, day, groups):
    columns = ['scope', 'up_count', 'turnover_cny', 'index_up_majority_down']
    previous = store.history('market_breadth', day, 19, columns)
    result = groups.copy()
    for ix, row in groups.iterrows():
        past = previous[previous.scope.eq(row.scope)]
        window = pd.concat([past, groups.loc[[ix], columns]], ignore_index=True).tail(20)
        if len(window) == 20:
            result.loc[ix, 'up_count_amount_corr_20d'] = window.up_count.corr(window.turnover_cny)
            result.loc[ix, 'index_up_majority_down_freq_20d_pct'] = window.index_up_majority_down.mean(skipna=False)*100
    return result


def sector(store,d,frame,stocks):
    frame=frame.copy();idx=store.frame('index_daily',d)
    returns=idx.set_index('wind_code').pct_chg.to_dict() if len(idx) else {}
    for code,k in [('000300.SH','csi300'),('000852.SH','csi1000')]:frame['relative_'+k+'_pp']=frame.pct_chg-returns.get(code,np.nan)
    total=stocks.loc[stocks.amt.gt(0),'amt'].sum(min_count=1) if len(stocks) else np.nan
    frame['market_turnover_share_pct']=frame.amt*100/total
    for col,source,ascending in [('strength_rank','pct_chg',False),('weakness_rank','pct_chg',True),('turnover_rank','amt',False)]:
        frame[col]=frame.groupby('level')[source].rank(method='min',ascending=ascending)
    if len(stocks):
        active=stocks[stocks.amt.gt(0)&stocks.pct_chg.notna()].copy()
        active['up_count']=active.pct_chg.gt(0);active['down_count']=active.pct_chg.lt(0)
        for level in (1,2):
            c='sw_l'+str(level)
            if c not in active:continue
            z=active.groupby(c).agg(up_count=('up_count','sum'),down_count=('down_count','sum'),observed_members=('wind_code','count'),member_turnover_cny=('amt','sum'))
            for f in z:frame.loc[frame.level.eq(level),f]=frame.loc[frame.level.eq(level),'wind_code'].map(z[f])
    return sector_rolling(store, d, frame)


def sector_rolling(store, d, frame):
    past=store.history('sector_rotation',d,5,['date','wind_code','close','strength_rank'])
    h=pd.concat([past,frame],ignore_index=True).sort_values(['wind_code','date'])
    g=h.groupby('wind_code');h['return_5d_pct']=g.close.pct_change(5,fill_method=None)*100
    h['top5_days_last5']=g.strength_rank.transform(lambda v:v.le(5).where(v.notna()).rolling(5).sum())
    prev=g.strength_rank.shift();h['entered_top5']=(h.strength_rank.le(5)&prev.gt(5)).where(prev.notna()&h.strength_rank.notna())
    return h[h.date.eq(d)]


def futures(store,d,frame):
    h=pd.concat([store.history('futures_daily',d,20,['date','wind_code','oi','volume']),frame],ignore_index=True).sort_values(['wind_code','date'])
    g=h.groupby('wind_code');h['oi_change']=g.oi.diff();h['volume_change']=g.volume.diff()
    h['volume_oi_change_corr_20d']=np.nan
    for _,z in g:
        if len(z)>=20:h.loc[z.index[-1],'volume_oi_change_corr_20d']=z.volume.rolling(20).corr(z.oi_change).iloc[-1]
    f=h[h.date.eq(d)].sort_values(['product','delivery_date']).copy()
    f['maturity_slot']=f.groupby('product').cumcount()+1;f['tenor']=f.maturity_slot.map({1:'当月',2:'次月',3:'随后季月',4:'下一季月'})
    f['dte_calendar']=(pd.to_datetime(f.delivery_date)-pd.Timestamp(d)).dt.days
    if f.dte_calendar.lt(0).any() or (f.date<f.listed_date).any() or (f.date>f.last_trade_date).any():raise ValueError('Invalid real futures lifecycle')
    f['close_change']=f.close-f.pre_close;f['ret_1d_pct']=(div(f.close,f.pre_close)-1)*100
    a,b=f.close_change,f.oi_change
    f['price_oi_quadrant']=np.select([(a>0)&(b>0),(a>0)&(b<0),(a<0)&(b>0),(a<0)&(b<0)],['上涨增仓：新增仓位，方向待进一步识别','上涨减仓：平仓推动上涨','下跌增仓：新增仓位，方向待进一步识别','下跌减仓：平仓推动下跌'],default='持平或数据不足')
    return f


def basis(store,d,f):
    spot=store.frame('index_daily',d)
    if spot.empty:return pd.DataFrame()
    lineage = [field+suffix for field in ('close','settle','oi','legacy') for suffix in ('_request_id','_fetched_at_bjt')
               if field+suffix in f]
    b=f[['date','product','wind_code','tenor','maturity_slot','spot_code','close','settle','oi','dte_calendar',
         'ret_1d_pct','request_id','fetched_at_bjt',*lineage]].copy()
    lookup=spot.set_index('wind_code');b['spot_close']=b.spot_code.map(lookup.close)
    spot_receipts = lookup.request_id
    for field in ('legacy_request_id', 'close_request_id'):
        if field in lookup:
            spot_receipts = lookup[field].combine_first(spot_receipts)
    b['spot_request_id'] = b.spot_code.map(spot_receipts)
    b['basis_points']=b.close-b.spot_close;b['basis_pct']=div(b.basis_points,b.spot_close)*100
    b['annualized_basis_pct']=div(b.basis_pct*365,b.dte_calendar.where(b.dte_calendar>0))
    for n in (1,2,3,4):
        k=b[b.maturity_slot.eq(n)].set_index('product')
        b[f'slot{n}_code']=b['product'].map(k.wind_code);b[f'spread_vs_slot{n}_points']=b.close-b['product'].map(k.close)
    for p in FUT:b['excess_vs_'+p+'_pp']=b.ret_1d_pct-b.maturity_slot.map(b[b['product'].eq(p)].set_index('maturity_slot').ret_1d_pct)
    return b


def etf(store,d,new):
    history=store.history('etf_flow',d,59,['date','wind_code','unit_total','nav','nav_adj',
                                            'estimated_net_creation_cny','nav_source_confirmed'])
    prev=history[history.date.eq(history.date.max())].set_index('wind_code') if len(history) else history.set_index('wind_code')
    prevshares=new.wind_code.map(prev.unit_total);prevnav=new.wind_code.map(prev.nav);prevadj=new.wind_code.map(prev.nav_adj)
    # A provisional T-1 snapshot can repeat T-2. A gap must not become a one-day flow.
    prior_day = max((day for day in store.calendar() if day < d), default=None)
    confirmed = prev.nav_source_confirmed.eq(True)
    # The immutable historical pack predates the flag. Its final day may be provisional.
    if prior_day and prior_day < store.cutoff and not store.status('etf_flow', prior_day).get('path'):
        confirmed = confirmed | prev.nav_source_confirmed.isna()
    confirmed = confirmed & prev.unit_total.gt(0) & prev.nav.gt(0)
    prior_ok = new.wind_code.map(confirmed).eq(True)
    if history.empty or history.date.max() != prior_day:
        prior_ok[:] = False
    prevshares = prevshares.where(prior_ok)
    new['share_change_units']=new.unit_total-prevshares
    navjump=((new.nav/prevnav)/(new.nav_adj/prevadj)-1).abs().gt(.03)
    ratio = pd.to_numeric(new.fund_splitratio, errors='coerce')
    split=ratio.gt(0)&ratio.ne(1);guard=split|navjump|~new.nav_source_confirmed|new.unit_total.le(0)|prevshares.le(0)|new.nav.le(0)
    new['estimated_net_creation_cny']=(new.share_change_units*new.nav).where(~guard)
    new['estimated_aum_cny']=(new.unit_total*new.nav).where(new.nav_source_confirmed)
    new.loc[~new.nav_source_confirmed,'share_change_units']=np.nan
    new['flow_quality']=np.where(~new.nav_source_confirmed,'等待份额与净值披露',np.where(split|navjump,'折算或净值跳变','已核对输入'))
    new['flow_event_flag']=np.where(~new.nav_source_confirmed,'等待份额与净值披露',np.where(split|navjump,'折算或净值跳变，申赎留空',''))
    pending = new.nav_source_confirmed.eq(True) & ~prior_ok
    new.loc[pending, ['flow_quality','flow_event_flag']] = '前一交易日份额未确认，申赎留空'
    h=pd.concat([history,new],ignore_index=True).sort_values(['wind_code','date'])
    for n in (5,20,60):h[f'flow_{n}d_cny']=h.groupby('wind_code').estimated_net_creation_cny.transform(lambda v:v.rolling(n).sum())
    return h[h.date.eq(d)]


def margins(store, d, stocks, total):
    """Keep partial observations in stock_daily. Only comparable groups feed signals."""
    sessions = sorted({day for day in store.calendar() if day < d})[-20:]
    rows = []
    if len(stocks):
        columns = ['wind_code', 'mrg_long_bal', 'mkt_cap_ard', *STYLE.values()]
        prior = store.frame('stock_daily', sessions[-1], columns) if sessions else pd.DataFrame()
        prior_groups = stock_groups(prior.set_index('wind_code', drop=False)) if len(prior) else {}
        expected = expected_codes(store, d, stocks, previous=(sessions[-1], prior) if sessions else None)
        stocks = stocks.set_index('wind_code', drop=False)
        if 'mrg_long_bal' not in stocks:
            stocks['mrg_long_bal'] = np.nan
        for scope, sub in stock_groups(stocks).items():
            stamps = sub.get('margin_fetched_at_bjt', sub.get('fetched_at_bjt', pd.Series(dtype=str)))
            row = dict(date=d, scope=scope, source='WSS 股票历史成分汇总', snapshot_members=len(sub),
                       latest_fetch_bjt=stamps.max(), **scope_coverage(sub, expected, whole=scope=='ALL_A'))
            fine = sub.mrg_long_bal.where(sub.mrg_long_bal.ge(0)).dropna()
            previous = prior_groups.get(scope)
            matched = pd.Series(dtype=float)
            if previous is not None:
                old = previous.mrg_long_bal.where(previous.mrg_long_bal.ge(0)).dropna()
                common = old.index.intersection(fine.index)
                matched = fine.loc[common] - old.loc[common]
            row['comparable_members_1d'] = len(matched)
            row['comparable_net_financing_1d_cny'] = matched.sum(min_count=1)
            ok = row['margin_coverage_ok']
            for field in MARGIN_FIELDS:
                col = sub.get(field, pd.Series(dtype=float))
                row[field+'_observed'] = col.count()
                row[field] = col.sum(min_count=1) if ok else np.nan
            for k in (5,10,20):
                row[f'top{k}_financing_share_pct'] = (fine.nlargest(k).sum()/fine.sum()*100
                                                       if ok and len(fine)>=k and fine.sum()>0 else np.nan)
            rows.append(row)
    if total and total.get('close') is not None and total['close'] > 0:
        rows.append(dict(date=d,scope='EDB_M0075992',source='Wind EDB M0075992',wind_edb_code='M0075992',margin_combined_edb_raw=total['close'],amount_unit_multiplier_to_cny=1e8,margin_combined_cny=total['close']*1e8,request_id=total['request_id'],latest_fetch_bjt=total['fetched_at_bjt']))
    f = pd.DataFrame(rows)
    if 'mrg_long_bal' not in f:
        return f
    columns = ['date','scope','mrg_long_bal','index_return_pct','margin_coverage_ok']
    past = store.history('margin_financing', d, 20, columns)
    # A missed session must not silently move the starting point of a difference.
    history = past.set_index(['date','scope'])
    balances = history.mrg_long_bal.mask(history.margin_coverage_ok.eq(False).fillna(False))
    for n in (1,5,20):
        lag = balances.xs(sessions[-n]) if len(sessions)>=n and sessions[-n] in history.index.levels[0] else {}
        f[f'net_financing_{n}d_cny'] = f.mrg_long_bal - f.scope.map(lag)
    idx = store.frame('index_daily',d,['wind_code','ret_1d_pct']).set_index('wind_code')
    f['benchmark_code'] = f.scope.map(lambda k:'000300.SH' if k in ('ALL_A','CAP_TOP300') else '000852.SH' if k=='CAP_BOTTOM1000' else k)
    f['index_return_pct'] = f.benchmark_code.map(idx.ret_1d_pct)
    daily = f.net_financing_1d_cny
    f['balance_increase_on_index_decline'] = (daily.gt(0) & f.index_return_pct.lt(0)).where(daily.notna() & f.index_return_pct.notna())
    f['financing_buy_minus_repay'] = f.mrg_long_amt - f.mrg_long_repay
    f['net_financing_return_corr_20d'] = np.nan
    if len(sessions) == 20:
        for ix, row in f.loc[daily.notna() & f.index_return_pct.notna()].iterrows():
            keys = pd.MultiIndex.from_product([sessions, [row.scope]])
            series = balances.reindex(keys)
            if series.isna().any():
                continue
            changes = pd.Series([*series.tolist(), row.mrg_long_bal]).diff().iloc[1:]
            returns = pd.Series([*history.index_return_pct.reindex(keys).tolist()[1:], row.index_return_pct])
            if returns.notna().all() and changes.nunique()>1 and returns.nunique()>1:
                f.loc[ix,'net_financing_return_corr_20d'] = changes.reset_index(drop=True).corr(returns)
    return f


def rebuild_margins(store, day, total=None, *, checked_window=None, failures=()):
    """Replace derived columns (including nulls) without losing a dated EDB disclosure."""
    old = store.frame('margin_financing', day)
    stocks = store.frame('stock_daily', day)
    result = margins(store, day, stocks, total)
    if not total and len(old):
        edb = old.loc[old.scope.eq('EDB_M0075992') & old.margin_combined_cny.gt(0)]
        if len(edb):
            result = pd.concat([result, edb], ignore_index=True)
    if result.empty:
        store.mark('margin_financing', day, 'deferred', '逐股余额及市场两融总额待披露', checked_window=checked_window)
        return 0
    check, status, reason = coverage_metadata(store, day, result, reference_day(store, day))
    if failures:
        reason = (reason+' '+str(sorted(set(failures),key=str))).strip()
    return store.put('margin_financing', day, result, ['date', 'scope'], replace_rows=True,
                     status=status, reason=reason, margin_coverage=check,
                     checked_window=checked_window if status == 'deferred' else None)


def member_features(store,d,frame):
    f=frame.copy()
    for c in ('long_position','short_position','long_position_increase','short_position_increase'):
        if c not in f:f[c]=np.nan
    f['member_net_reported_legs']=f.long_position-f.short_position
    f['member_net_change_reported_legs']=f.long_position_increase-f.short_position_increase
    ident=['date','wind_code','member_name']
    for side in ('long','short'):
        a,b='ranked_'+side+'_oi','ranked_'+side+'_change'
        sub=f[f.board.eq(side)][ident+[side+'_position',side+'_position_increase']].rename(columns={side+'_position':a,side+'_position_increase':b})
        f=f.drop(columns=[a,b],errors='ignore').merge(sub,on=ident,how='left',validate='many_to_one')
    f['both_top20']=f.ranked_long_oi.notna()&f.ranked_short_oi.notna()
    f['matched_member_net_oi']=f.ranked_long_oi-f.ranked_short_oi;f['matched_member_net_change']=f.ranked_long_change-f.ranked_short_change
    seats=f[ident+['ranked_long_oi','ranked_short_oi','ranked_long_change','ranked_short_change','both_top20','matched_member_net_oi','matched_member_net_change']].drop_duplicates(ident)
    store.put('analysis/member_net_by_seat',d,seats,ident,replace_rows=True)
    fut=store.frame('futures_daily',d).set_index('wind_code')
    rows=[]
    for (c,side),s in f.groupby(['wind_code','board']):
        row=dict(date=d,wind_code=c,board=side,members=len(s))
        for n in (5,10,20):
            group=s[s.ranks<=n]
            key=f'top{n}_oi';row[key]=group[side+'_position'].sum(min_count=n)
            row[f'top{n}_change_reported']=group[side+'_position_increase'].sum(min_count=n)
            oi=fut.loc[c,'oi'] if c in fut.index else np.nan
            row['oi']=oi;row[f'top{n}_share_pct']=row[key]/oi*100 if pd.notna(oi) and oi>0 else np.nan
        rows.append(row)
    summary=pd.DataFrame(rows)
    for out,col in [('top20_long_minus_short','top20_oi'),('top20_net_member_change','top20_change_reported')]:
        w=summary.pivot(index='wind_code',columns='board',values=col).reindex(columns=['long','short'])
        summary[out]=summary.wind_code.map(w.long-w.short)
    store.put('analysis/member_concentration',d,summary,['date','wind_code','board'],replace_rows=True)
    return f


def cross_features(store,d,f):
    hist=store.history('cross_asset',d,42,['date','wind_code','close','asset_type'])
    h=pd.concat([hist,f],ignore_index=True).sort_values(['wind_code','date'])
    g=h.groupby('wind_code')
    for n in (1,5,20):
        r=g.close.pct_change(n,fill_method=None)*100;rate=h.asset_type.eq('rate')
        h[f'ret_{n}d_pct']=r.where(~rate);h[f'change_{n}d_bp']=(g.close.diff(n)*100).where(rate)
        h[f'relative_rate_change_{n}d_pct']=r.where(rate)
    return h[h.date.eq(d)]


def etf_groups(store,d):
    f=store.frame('etf_flow',d)
    g=f.groupby('index_code').estimated_net_creation_cny
    a=g.agg(['count','size','sum']).rename(columns={'count':'usable_etfs','size':'queried_etfs','sum':'estimated_net_creation_cny'}).reset_index()
    a['date']=d;a['estimated_net_creation_cny']=a.estimated_net_creation_cny.where(a.usable_etfs.eq(a.queried_etfs)&a.usable_etfs.gt(0))
    h=pd.concat([store.history('analysis/etf_index_flows',d,59,['date','index_code','estimated_net_creation_cny']),a],ignore_index=True).sort_values(['index_code','date'])
    for n in (5,20,60):h[f'flow_{n}d_cny']=h.groupby('index_code').estimated_net_creation_cny.transform(lambda v:v.rolling(n).sum())
    h=h[h.date.eq(d)].copy();h['flow_rank']=h.estimated_net_creation_cny.rank(ascending=False,method='min')
    store.put('analysis/etf_index_flows',d,h,['date','index_code'],replace_rows=True)


def aligned_cross(store,d):
    days=[c for c in store.calendar() if c<=d][-130:]
    if d not in days:return
    cols=['date','wind_code','asof_alignment','asset_type','ret_1d_pct','change_1d_bp']
    f=pd.concat([store.history('cross_asset',d,190,cols),store.frame('cross_asset',d,cols)],ignore_index=True)
    if f.empty:return
    dates=np.array(days);aligned=[]
    for code,g in f.groupby('wind_code'):
        shift=g.asof_alignment.iloc[0]=='next_A_session'
        pos=np.searchsorted(dates,g.date.to_numpy(),side='right' if shift else 'left')
        mask=(pos<len(days)) & g.date.ge(days[0]).to_numpy()
        sub=g.loc[mask].copy()
        if sub.empty:continue
        sub['a_date']=dates[pos[mask]]
        rate=sub.asset_type.iloc[0]=='rate'
        for day,grp in sub.groupby('a_date'):
            v=grp.change_1d_bp if rate else grp.ret_1d_pct
            value=(v.sum() if rate else ((1+v/100).prod()-1)*100) if v.notna().all() else np.nan
            aligned.append(dict(a_date=day,wind_code=code,date=grp.date.max(),first_source_date=grp.date.min(),source_sessions=len(grp),move=value))
    if not aligned:return
    a=pd.DataFrame(aligned);wide=a.pivot(index='a_date',columns='wind_code',values='move').reindex(days)
    idx=pd.concat([store.history('index_daily',d,130,['date','wind_code','ret_1d_pct']),store.frame('index_daily',d,['date','wind_code','ret_1d_pct'])])
    benchmarks=idx.pivot(index='date',columns='wind_code',values='ret_1d_pct').reindex(days)
    current=a[a.a_date.eq(d)].copy()
    for code,abbr in [('000300.SH','csi300'),('000852.SH','csi1000')]:
        if code in benchmarks:
            corr=wide.apply(lambda s:s.rolling(60,min_periods=40).corr(benchmarks[code]).iloc[-1])
            current['rolling_corr_60_'+abbr]=current.wind_code.map(corr)
    if len(current):store.put('analysis/cross_asset_rolling_corr',d,current,['a_date','wind_code'],replace_rows=True)
    legs={'SPX.GI':1,'NDX.GI':1,'HG.CMX':1,'VIX.GI':-1}
    row={'a_date':d}
    for code,sign in legs.items():
        x=wide.get(code,pd.Series(np.nan,index=days))
        past=x.shift().rolling(60,min_periods=40)
        row[code]=sign*(x.iloc[-1]-past.mean().iloc[-1])/past.std().iloc[-1] if past.std().iloc[-1]>0 else np.nan
    z=pd.Series([row[c] for c in legs]);row['observed_legs']=int(z.notna().sum())
    row['risk_appetite_equal_weight_z']=z.mean() if z.notna().all() else np.nan
    store.put('analysis/cross_asset_risk_appetite',d,pd.DataFrame([row]),['a_date'],replace_rows=True)


def style(store,d):
    ix=store.frame('index_daily',d)
    if len(ix)<2:return
    v=ix.set_index('wind_code')
    if not {'000300.SH','000852.SH'}<=set(v.index):return
    row={'date':d}
    for n in (1,5,20):
        c=f'ret_{n}d_pct';row[f'small_minus_large_{n}d_pp']=v.at['000852.SH',c]-v.at['000300.SH',c]
    for code in ('000300.SH','000852.SH'):row[code+'_return_pct']=v.at[code,'ret_1d_pct']
    old=store.history('analysis/style_relative_performance',d,1,['small_minus_large_5d_pp'])
    if len(old):
        x=old.iloc[-1,0];y=row['small_minus_large_5d_pp']
        row['relative_leader_change_5d']='中证1000转为领先' if x<=0<y else ('沪深300转为领先' if x>=0>y else '')
    b=store.frame('market_breadth',d)
    if len(b) and (b.scope=='ALL_A').any():
        market=b[b.scope.eq('ALL_A')].iloc[0]
        for c in ('cap_large_minus_small_up_share_pp','csi300_minus1000_up_share_pp'):row[c]=market.get(c)
        row['all_a_advancers']=market.up_count;row['all_a_decliners']=market.down_count
    store.put('analysis/style_relative_performance',d,pd.DataFrame([row]),['date'],replace_rows=True)


def matured_labels(store,d):
    # Write only labels for which the ending close is already observed.
    sessions=[s for s in store.calendar() if s<=d]
    curr=store.frame('index_daily',d,['date','wind_code','close'])
    if not len(curr):return
    store.put('analysis/index_forward_labels',d,curr,['date','wind_code'])
    target=curr.set_index('wind_code').close
    for horizon in (1,3,5,20):
        if len(sessions)<=horizon:continue
        day=sessions[-1-horizon];before=store.frame('index_daily',day,['date','wind_code','close'])
        if not len(before):continue
        before[f'target_end_{horizon}d']=d
        before[f'forward_return_{horizon}d_pct']=((before.wind_code.map(target)/before.close)-1)*100
        store.put('analysis/index_forward_labels',day,before,['date','wind_code'])
