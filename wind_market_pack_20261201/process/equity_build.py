from market_build import *

def fraction(n,d): return n*100/d if d else np.nan

def breadth_row(f,day,scope):
    ret=num(f.pct_chg); amount=num(f.amt)
    trading=f.active; usable=trading & ret.notna(); both=usable&amount.notna()
    up=usable&ret.gt(0);down=usable&ret.lt(0);flat=usable&ret.eq(0)
    total=amount[both].sum(min_count=1)
    r=dict(date=day,scope=scope,member_count=len(f),traded_count=int(trading.sum()),return_count=int(usable.sum()),
           up_count=int(up.sum()),down_count=int(down.sum()),flat_count=int(flat.sum()),median_return_pct=ret[usable].median(),
           median_turnover_cny=amount[trading].median(),turnover_cny=amount[trading].sum(min_count=1),
           turnover_with_return_cny=total,up_amount_pct=fraction(amount[up&both].sum(),total),down_amount_pct=fraction(amount[down&both].sum(),total),
           net_advances_pct=fraction(up.sum()-down.sum(),usable.sum()),up_pct=fraction(up.sum(),usable.sum()),
           limit_status_count=int((usable&f.maxupordown.notna()).sum()),latest_fetch_bjt=f.fetched_at_bjt.max() if len(f) else None)
    limit=num(f.maxupordown)
    r['limit_up_count']=int((usable&limit.eq(1)).sum()) if r['limit_status_count'] else None
    r['limit_down_count']=int((usable&limit.eq(-1)).sum()) if r['limit_status_count'] else None
    for n in (20,60):
        for term in ('high','low'):
            col=f[f'new_{term}_{n}'].dropna()
            r[f'new_{term}_{n}_eligible']=len(col);r[f'new_{term}_{n}_count']=int(col.sum()) if len(col) else np.nan
        ma=f[f'above_ma_{n}'].dropna();r[f'ma{n}_eligible']=len(ma);r[f'above_ma{n}_pct']=fraction(ma.sum(),len(ma))
        r[f'ma{n}_from_daily_returns']=int(f[f'ma_return_method_{n}'].sum())
        r[f'ma{n}_from_adjusted_close']=len(ma)-r[f'ma{n}_from_daily_returns']
        for side in ('high','low'):
            v=f[f'closing_{side}_{n}'].dropna();r[f'closing_{side}_{n}_count']=int(v.sum()) if len(v) else np.nan
            r[f'closing_{side}_{n}_eligible']=len(v)
    return r

def stock_summaries(idx):
    from history_normalize import export_dates
    paths=export_dates()
    paths.update({p.stem:p for p in (PROC/'equity_days').glob('*.parquet')})
    days=calendar(API(True));dated={d:i for i,d in enumerate(days)}
    breadth=[];sector=[];margins=[]
    from collections import deque
    trail=deque(maxlen=60); prev=-2
    full_index=pd.Index([r['wind_code'] for r in info('equity_universe.json',{})['listing_fields']]).drop_duplicates()
    from sector_history import dated_classifications,add_sector_counts
    sector_sources=dated_classifications()
    extra_fields=info('extra_margin_fields.json',[])
    margin_fields=list(dict.fromkeys([f for f in STOCK_MARGIN.split(',') if f in info('equity_fields.json',[])]+extra_fields))
    for _,p in sorted(paths.items()):
        day=p.stem;f=pd.read_parquet(p)
        if f.wind_code.duplicated().any():raise ValueError('duplicate stock '+day)
        if dated[day]!=prev+1: trail.clear()
        prev=dated[day];f=f.set_index('wind_code',drop=False)
        method='WSD' if 'quote_method' in f else 'WSS'
        has_status='trade_status' in f
        f['active']=num(f.amt).gt(0)
        if has_status:f['active'] &= (f.trade_status.astype(str).str.contains('交易|上市') & ~f.trade_status.astype(str).str.contains('停牌|暂停|退市整理期停'))
        for col in ('close','high','low','adjfactor','maxupordown'):
            if col not in f:f[col]=np.nan
        prices=pd.DataFrame({k:num(f[k]).where(f.active & num(f[k]).gt(0))*num(f.adjfactor).where(num(f.adjfactor).gt(0)) for k in ['close','high','low']})
        prices['gross']=1+num(f.pct_chg).where(f.active&num(f.pct_chg).gt(-100))/100
        positions=full_index.get_indexer(f.index)
        if np.any(positions<0):raise ValueError('Security missing from dated universe union '+day)
        values=np.full((4,len(full_index)),np.nan)
        values[:,positions]=prices[['close','high','low','gross']].to_numpy(dtype=float,na_value=np.nan).T
        trail.append(values)
        history=np.stack(trail)
        for n in (20,60):
            for key in ('new_high','new_low','above_ma','closing_high','closing_low'):f[f'{key}_{n}']=np.nan
            f[f'ma_return_method_{n}']=False
            if len(trail)<n:continue
            window=history[-n:]
            for i,k,func,test in [(1,'high',np.max,np.greater_equal),(2,'low',np.min,np.less_equal)]:
                val=func(window[:,i],axis=0)
                f[f'new_{k}_{n}']=np.where(np.isfinite(val),test(window[-1,i],val),np.nan)[positions]
            # A positive scale cancels in a price/MA comparison. Relative close levels use only
            # consecutive observed gross returns. A missing return invalidates the whole window.
            chain=np.cumprod(window[:,3],axis=0)
            cash=window[:,0];cash_ok=np.isfinite(cash).all(axis=0);chain_ok=np.isfinite(chain).all(axis=0)
            usable=cash_ok|chain_ok
            levels=np.where(cash_ok[None,:],cash,chain)
            average=levels.mean(axis=0);last=levels[-1]
            f[f'above_ma_{n}']=np.where(usable,last>average,np.nan)[positions]
            f[f'ma_return_method_{n}']=(~cash_ok&chain_ok)[positions]
            for k,extreme in [('high',np.max),('low',np.min)]:
                bound=extreme(levels,axis=0)
                f[f'closing_{k}_{n}']=np.where(usable,np.isclose(last,bound,rtol=1e-10,atol=1e-13),np.nan)[positions]
        if day<START: continue
        sets={'ALL_A':f,**{k:f[f[v].eq(True)] for k,v in STYLE.items() if v in f}}
        if 'mkt_cap_ard' in f:
            cap=num(f.mkt_cap_ard).dropna();cap=cap[cap>0]
            if len(cap)>=1300:
                sets['CAP_TOP300']=f.loc[cap.nlargest(300).index];sets['CAP_BOTTOM1000']=f.loc[cap.nsmallest(1000).index]
        for k,sub in sets.items():
            if sub.empty:continue
            row=breadth_row(sub,day,k)
            row['quote_method']=method
            row['activity_basis']='交易状态与正成交额' if has_status else '正成交额'
            row['return_codes_requested']=int(sub.pct_chg_request_id.notna().sum()) if 'pct_chg_request_id' in sub else len(sub)
            row['amount_codes_requested']=int(sub.amt_request_id.notna().sum()) if 'amt_request_id' in sub else len(sub)
            row['both_quote_fields_queried_for_group']=min(row['return_codes_requested'],row['amount_codes_requested'])==len(sub)
            basis=f.universe_basis.iloc[0] if 'universe_basis' in f else 'Wind逐日成分'
            row['universe_basis']=(basis if k=='ALL_A' else '当日Wind总市值分组' if k.startswith('CAP_') else 'Wind逐日指数成分')
            if k=='ALL_A':expected=int(f.universe_count.iloc[0]) if basis=='Wind逐日成分' else None
            elif k.startswith('CAP_'):expected=len(sub)
            else:expected=len(records(API(True).call('wset','sectorconstituent',f'date={day};windcode={k}'))) or len(sub)
            row['universe_expected']=expected;row['complete_membership']=row['member_count']==expected if expected is not None else None
            breadth.append(row)
            if not any(col in sub for col in margin_fields):continue
            m={'date':day,'scope':k,'source':method+' 股票历史成分汇总','snapshot_members':len(sub),'latest_fetch_bjt':sub.fetched_at_bjt.max()}
            for col in margin_fields:
                vals=num(sub[col]) if col in sub else pd.Series(dtype=float)
                q=col+'_request_id'
                count=int(sub[q].notna().sum()) if q in sub else len(sub) if col in sub else 0
                m[col]=vals.sum(min_count=1) if count==len(sub) else np.nan
                m[col+'_observed']=vals.notna().sum();m[col+'_queried']=count
            for n in (5,10,20):
                if 'mrg_long_bal' in sub:
                    v=num(sub.mrg_long_bal).dropna();m[f'top{n}_financing_share_pct']=fraction(v.nlargest(n).sum(),v.sum()) if len(v)>=n else np.nan
            margins.append(m)
        active=f[f.active & f.pct_chg.notna()].copy()
        add_sector_counts(sector,active,day,sector_sources)
    b=pd.DataFrame(breadth)
    cols=['date','scope','member_count','up_count','down_count','flat_count','median_return_pct','above_ma20_pct','above_ma60_pct']
    if not b.empty:
        parts=[]
        for k,g in b.groupby('scope'):
            g=g.sort_values('date').copy()
            code=('000300.SH' if k in ('ALL_A','CAP_TOP300') else '000852.SH' if k=='CAP_BOTTOM1000' else k); pr=idx[idx.wind_code==code].set_index('date').ret_1d_pct
            g['benchmark_code']=code;g['index_1d_return_pct']=g.date.map(pr)
            g['breadth_minus_index_pp']=g.median_return_pct-g.index_1d_return_pct
            qualified=g.return_count.gt(0) & g.index_1d_return_pct.notna()
            g['index_up_majority_down']=np.where(qualified,(g.index_1d_return_pct.gt(0)&g.down_count.gt(g.return_count/2)).astype(float),np.nan)
            full=g.set_index('date').reindex(days)
            g['up_count_amount_corr_20d']=g.date.map(full.up_count.rolling(20).corr(full.turnover_cny).clip(-1,1))
            g['index_up_majority_down_freq_20d_pct']=g.date.map(full.index_up_majority_down.rolling(20).mean()*100)
            parts.append(g)
        b=concat(parts)
        w=b.pivot(index='date',columns='scope',values='up_pct')
        if {'000300.SH','000852.SH'}<=set(w): b['csi300_minus1000_up_share_pp']=b.date.map(w['000300.SH']-w['000852.SH'])
        if {'CAP_TOP300','CAP_BOTTOM1000'}<=set(w):b['cap_large_minus_small_up_share_pp']=b.date.map(w.CAP_TOP300-w.CAP_BOTTOM1000)
    else: b=pd.DataFrame(columns=cols)
    out(FILES[1],b,['date','scope'])
    return b,concat(sector,['date','wind_code','level','up_count','down_count']),pd.DataFrame(margins)

def build_equity(idx):
    b,sector,margin=stock_summaries(idx)
    levels={code:int(l) for l,codes in info('sector_indices.json',{}).items() for code in codes}
    names={}
    ref=PROC/'sw_reference_codes.csv'
    if ref.exists():names.update(pd.read_csv(ref).set_index('wind_code').reference_name.to_dict())
    for raw in source('wss',lambda a:a[1]=='sec_name' and any(x.endswith('.SI') for x in a[0].split(','))):
        names.update({r['wind_code']:r['sec_name'] for r in srows(raw)})
    parts=[]
    for r in source('wsd',lambda a:a[0] in levels and a[1]=='close,pct_chg,amt,turn'):
        f=table(r)
        if f.empty:continue
        c=r['codes'][0];f['level']=levels[c];f['industry_name']=names.get(c)
        for col in ('close','pct_chg','amt','turn'):f[col]=num(f[col])
        f['return_5d_pct']=pct(f.close,5)
        parts.append(f[f.date>=START])
    s=concat(parts,['date','wind_code','level','industry_name','pct_chg','amt','turn'])
    if len(s):
        s=s[s[['close','pct_chg','amt','turn']].notna().any(axis=1)].merge(sector,on=['date','wind_code','level'],how='left',validate='one_to_one')
        for code,key in [('000300.SH','csi300'),('000852.SH','csi1000')]:
            s['relative_'+key+'_pp']=s.pct_chg-s.date.map(idx[idx.wind_code==code].set_index('date').pct_chg)
        market=b[b.scope=='ALL_A'].set_index('date')
        s['market_turnover_share_pct']=100*ratio(s.amt,s.date.map(market.turnover_cny)) if 'turnover_cny' in market else np.nan
        g=s.groupby(['date','level'])
        s['strength_rank']=g.pct_chg.rank(ascending=False,method='min');s['weakness_rank']=g.pct_chg.rank(ascending=True,method='min')
        s['turnover_rank']=g.amt.rank(ascending=False,method='min')
        s=s.sort_values(['wind_code','date'])
        s['top5_days_last5']=s.groupby('wind_code').strength_rank.transform(lambda v:v.le(5).where(v.notna()).rolling(5).sum())
        previous=s.groupby('wind_code').strength_rank.shift()
        previous_day=s.groupby('wind_code').date.shift()
        cal=calendar(API(True));adjacent=s.date.map(dict(zip(cal[1:],cal)))
        s['entered_top5']=(s.strength_rank.le(5)&previous.gt(5)).where(s.strength_rank.notna()&previous.notna()&previous_day.eq(adjacent))
    out(FILES[2],s,['date','level','strength_rank'] if len(s) else None)
    if margin.empty:margin=pd.DataFrame(columns=['date','scope','mrg_long_bal','mrg_short_bal','mrg_long_amt','mrg_long_repay','mrg_short_vol','mrg_short_repay'])
    from supplemental import margin_series
    margin,additional=margin_series(margin)
    if len(margin):
        margin=margin.sort_values(['scope','date'])
        merged=[]
        for scope,g in margin.groupby('scope'):
            g=g.set_index('date').sort_index()
            dates=[d for d in calendar(API(True)) if g.index.min()<=d<=g.index.max()]
            balance=g.mrg_long_bal.reindex(dates)
            for n in (1,5,20):g[f'net_financing_{n}d_cny']=balance.diff(n)
            code=scope if scope in INDICES else '000852.SH' if scope=='CAP_BOTTOM1000' else '000300.SH';g['benchmark_code']=code
            g['index_return_pct']=idx[idx.wind_code==code].set_index('date').ret_1d_pct
            net=g.net_financing_1d_cny;g['net_financing_return_corr_20d']=net.reindex(dates).rolling(20).corr(g.index_return_pct.reindex(dates)).clip(-1,1)
            g['balance_increase_on_index_decline']=np.where(net.notna()&g.index_return_pct.notna(),((net>0)&(g.index_return_pct<0)).astype(float),np.nan)
            g['financing_buy_minus_repay']=g.mrg_long_amt-g.mrg_long_repay
            merged.append(g.reset_index())
        margin=concat(merged)
    from final_sources import edb_margin_data
    margin=concat([margin,edb_margin_data()])
    out(FILES[9],margin,['date','scope'])
