"""Offline normalization, checks, and file export for cached WindPy responses."""
from market_extra import *
import csv
import numpy as np

AN=ROOT/'analysis'
AN.mkdir(exist_ok=True)
FILES=['01_index_daily','02_market_breadth','03_sector_rotation','04_futures_daily','05_futures_intraday_30m','06_futures_intraday_5m','07_futures_basis_spread','08_cffex_member_positions','09_etf_flow','10_margin_financing','11_options_surface','12_cross_asset','13_policy_news']
CHECKS={}
UNITS={}
META={}
def info(name,default=None):
    path=PROC/name
    return json.loads(path.read_text(encoding='utf8')) if path.exists() else default

def raw_entries():
    entries={}
    for line in (PROC/'api_calls.jsonl').read_text(encoding='utf8').splitlines():
        x=json.loads(line)
        if 'id' in x: entries[x['id']]=x
    return list(entries.values())

def source(method,accept):
    for e in ENTRIES:
        if e['method']==method and e['error']==0 and accept(e['args']):
            yield read_raw(e['id'])

def table(r):
    if r['error'] or len(r['codes'])!=1 or not r['times'] or len(r['fields'])!=len(r['data']): return pd.DataFrame()
    if any(len(v)!=len(r['times']) for v in r['data']): raise ValueError('time axis '+r['id'])
    f=pd.DataFrame(dict(zip(r['fields'],r['data'])))
    f['date']=[str(t)[:10] for t in r['times']]
    f['wind_code']=r['codes'][0];f['request_id']=r['id'];f['fetched_at_bjt']=r['finished']
    return f

def daily_with_latest(r):
    f=table(r)
    if f.empty or r['args'][3]!=END or END not in set(f.date):return f
    c,fields,_,_,opt=r['args']
    last=API(True).call('wsd',c,fields,END,END,opt)
    if last['error'] or last['fields']!=r['fields'] or last['codes']!=[c] or [str(t)[:10] for t in last['times']]!=[END]:return f
    return pd.concat([f[f.date!=END],table(last)],ignore_index=True)

def concat(parts,cols=()):
    usable=[f for f in parts if f is not None and len(f)]
    return pd.concat(usable,ignore_index=True) if usable else pd.DataFrame(columns=list(cols))
def num(x): return pd.to_numeric(x,errors='coerce').replace([np.inf,-np.inf],np.nan).where(lambda a:a.abs()<1e100)
def ratio(a,b):
    denominator=num(b)
    return num(a).div(denominator.where(denominator.ne(0)))
def pct(s,n=1): return ratio(s,s.shift(n)).sub(1).mul(100)
def draw(x): return np.min(x/np.maximum.accumulate(x)-1)*100
def out(name,f,sort=None):
    if sort and not f.empty: f=f.sort_values(sort,kind='stable')
    f=f.replace([np.inf,-np.inf],np.nan)
    path=ROOT/(name+'.csv') if name in FILES else AN/(name+'.csv')
    f.to_csv(path,index=False,encoding='utf-8-sig',float_format='%.12g')
    return f

def indexes():
    parts=[]
    for r in source('wsd',lambda a:a[0] in INDICES and a[2]==WARM and ',' in a[1]):
        f=daily_with_latest(r).sort_values('date'); c=f.close.where(f.close>0)
        for n in (1,3,5,10,20,60,120): f[f'ret_{n}d_pct']=pct(c,n)
        for n in (5,10,20,55,100,255): f[f'ma_{n}']=c.rolling(n).mean()
        for n in (5,20,60): f[f'ema_{n}']=c.ewm(span=n,adjust=False,min_periods=n).mean()
        tr=pd.concat([(f.high-f.low),(f.high-f.pre_close).abs(),(f.low-f.pre_close).abs()],axis=1).max(axis=1,skipna=False)
        f['atr_14_sma']=tr.rolling(14).mean()
        for n in (20,60):
            f[f'rv_{n}d_pct']=np.log(c/c.shift()).rolling(n).std()*np.sqrt(252)*100
            f[f'max_drawdown_{n}d_pct']=c.rolling(n).apply(draw,raw=True)
        f['name']=INDICES[r['codes'][0]]
        parts.append(f)
    allidx=concat(parts);bench=allidx[allidx.wind_code=='000300.SH'].set_index('date')
    for n in (1,3,5,10,20,60,120):
        field=f'ret_{n}d_pct'
        allidx[f'excess_{n}d_pp']=allidx[field]-allidx.date.map(bench[field])
    return out(FILES[0],allidx[allidx.date>=START],['date','wind_code'])

def futures(idx):
    c=contracts(API(offline=True));parts=[]
    for r in source('wsd',lambda a:a[0] in c and a[1]==FUT_FIELDS and a[2]!=END):
        f=daily_with_latest(r);code=r['codes'][0];m=c[code]
        f['product']=code[:2];f['spot_code']=FUT[code[:2]]
        f['listed_date']=m['contract_issue_date'][:10];f['last_trade_date']=m['last_trade_date'][:10]
        f['delivery_date']=m['last_delivery_month'][:10] if m.get('last_delivery_month') else None
        f['directory_request_id']=m['request_id'];f['delivery_month']=m['delivery_month']
        f=f[f.date.between(max(START,f.listed_date.iloc[0]),f.last_trade_date.iloc[0])].copy()
        f['dte_calendar']=(pd.to_datetime(f.delivery_date)-pd.to_datetime(f.date)).dt.days
        f['oi_change']=f.oi.diff();f['volume_change']=f.volume.diff()
        f['close_change']=f.close-f.pre_close;f['ret_1d_pct']=(ratio(f.close,f.pre_close)-1)*100
        q=[(f.close_change>0)&(f.oi_change>0),(f.close_change>0)&(f.oi_change<0),(f.close_change<0)&(f.oi_change>0),(f.close_change<0)&(f.oi_change<0)]
        f['price_oi_quadrant']=np.select(q,['上涨增仓：新增仓位，方向待进一步识别','上涨减仓：平仓推动上涨','下跌增仓：新增仓位，方向待进一步识别','下跌减仓：平仓推动下跌'],default='持平或数据不足')
        f['volume_oi_change_corr_20d']=f.volume.rolling(20).corr(f.oi_change).clip(-1,1)
        parts.append(f)
    ff=concat(parts).sort_values(['date','product','delivery_date']);ff['maturity_slot']=ff.groupby(['date','product']).cumcount()+1
    ff['tenor']=ff.maturity_slot.map({1:'当月',2:'次月',3:'随后季月',4:'下一季月'})
    ff['contract_type']='listed_future'
    ff=out(FILES[3],ff)
    out('contracts_at_cutoff',ff[ff.date.eq(END)][['date','product','wind_code','tenor','listed_date','last_trade_date','delivery_date','dte_calendar','spot_code','directory_request_id']],['product','delivery_date'])
    b=ff[['date','product','wind_code','tenor','maturity_slot','spot_code','close','settle','oi','dte_calendar','ret_1d_pct','request_id','fetched_at_bjt']].merge(idx[['date','wind_code','close','request_id']].rename(columns={'wind_code':'spot_code','close':'spot_close','request_id':'spot_request_id'}),on=['date','spot_code'],how='left',validate='many_to_one')
    b['basis_points']=b.close-b.spot_close;b['basis_pct']=ratio(b.basis_points,b.spot_close)*100
    b['annualized_basis_pct']=ratio(b.basis_pct*365,b.dte_calendar.where(b.dte_calendar>0))
    lookup=b.set_index(['date','product','maturity_slot'])
    for slot in (1,2,3,4):
        indexes=pd.MultiIndex.from_arrays([b.date,b['product'],[slot]*len(b)])
        b[f'slot{slot}_code']=lookup.wind_code.reindex(indexes).to_numpy()
        b[f'spread_vs_slot{slot}_points']=b.close-lookup.close.reindex(indexes).to_numpy()
    for product in FUT:
        benchmark=b[b['product']==product].set_index(['date','maturity_slot']).ret_1d_pct
        b[f'excess_vs_{product}_pp']=b.ret_1d_pct-benchmark.reindex(pd.MultiIndex.from_frame(b[['date','maturity_slot']])).to_numpy()
    out(FILES[6],b,['date','product','maturity_slot'])
    bar_coverage=[]
    for size,k in [(30,4),(5,5)]:
        parts=[];collisions=0
        for r in source('wsi',lambda a:a[0] in c and a[1].startswith('open,high,low,close,volume') and f'BarSize={size};' in a[-1]):
            f=table(r)
            if f.empty:continue
            f['timestamp_bjt']=[str(x)[:19]+'+08:00' for x in r['times']]
            f['product']=r['codes'][0][:2]
            parts.append(f)
        d=concat(parts,['date','wind_code','timestamp_bjt']); keys=['timestamp_bjt','wind_code']
        if len(d):
            collisions=int(d.duplicated(keys).sum())
            if collisions and d[d.duplicated(keys,keep=False)].groupby(keys).close.nunique().gt(1).any(): raise ValueError('conflicting minute close')
            d=d.drop_duplicates(keys)
        out(FILES[k],d,keys)
        days=[v for v in calendar(API(True)) if v>=('2026-10-01' if size==30 else calendar(API(True))[-20])]
        expected=sum(sum(m['contract_issue_date'][:10]<=v<=m['last_trade_date'][:10] for m in c.values()) for v in days)*(240//size)
        CHECKS[FILES[k]]=dict(expected_bars=expected,received_bars=len(d),missing_bars=expected-len(d),overlap_rows_reconciled=collisions)
        observed=d.assign(clock=d.timestamp_bjt.str[11:16]).groupby(['date','wind_code']).clock.agg(set).to_dict()
        ends={f'{t//60:02}:{t%60:02}' for start in (570,780) for t in range(start+size,start+121,size)}
        for day in days:
            for code,m in c.items():
                if not m['contract_issue_date'][:10]<=day<=m['last_trade_date'][:10]:continue
                got=observed.get((day,code),set())
                bar_coverage.append(dict(date=day,wind_code=code,bar_minutes=size,expected=len(ends),received=len(got),
                    missing_count=len(ends-got),missing_bar_end_bjt=','.join(sorted(ends-got)),unexpected_bar_end_bjt=','.join(sorted(got-ends))))
    out('minute_coverage_by_contract_day',pd.DataFrame(bar_coverage),['bar_minutes','date','wind_code'])
    return ff,b

def members(ff):
    part=[]; keys=['date','wind_code','board','ranks']
    for r in source('wset',lambda a:a[0]=='futureoir'):
        attrs=dict(item.split('=',1) for item in r['args'][1].split(';'));code=attrs['wind_code']
        data=records(r)
        if not data:continue
        f=pd.DataFrame(data);f=f[f.ranks.between(1,20)].copy();f['date']=f.date.str[:10];f['wind_code']=code
        f['board']=attrs['order_by'];f['request_id']=r['id'];f['fetched_at_bjt']=r['finished'];part.append(f)
    stacked=concat(part).sort_values('fetched_at_bjt')
    dup=stacked[stacked.duplicated(keys,keep=False)]
    changes=(dup.groupby(keys)[['long_position','short_position','long_position_increase','short_position_increase']].nunique().gt(1).any(axis=1).sum() if len(dup) else 0)
    d=stacked.drop_duplicates(keys,keep='last').copy()
    CHECKS[FILES[7]]=dict(raw_board_rows=len(stacked),repeated_observations=len(stacked)-len(d),changed_overlap_keys=int(changes),selection='latest actual Wind receipt for date, contract, side and rank')
    d['member_net_reported_legs']=d.long_position-d.short_position
    d['member_net_change_reported_legs']=d.long_position_increase-d.short_position_increase
    identity=['date','wind_code','member_name']
    for side in ('long','short'):
        ranked=d[d.board.eq(side)][identity+[side+'_position',side+'_position_increase']].rename(columns={side+'_position':'ranked_'+side+'_oi',side+'_position_increase':'ranked_'+side+'_change'})
        if ranked.duplicated(identity).any():raise ValueError('Ambiguous member on '+side+' board')
        d=d.merge(ranked,how='left',on=identity,validate='many_to_one')
    d['both_top20']=d.ranked_long_oi.notna()&d.ranked_short_oi.notna()
    d['matched_member_net_oi']=d.ranked_long_oi-d.ranked_short_oi
    d['matched_member_net_change']=d.ranked_long_change-d.ranked_short_change
    out(FILES[7],d,keys)
    by_seat=d[identity+['ranked_long_oi','ranked_short_oi','ranked_long_change','ranked_short_change','both_top20','matched_member_net_oi','matched_member_net_change']].drop_duplicates(identity)
    out('member_net_by_seat',by_seat,identity)
    summaries=[]
    for (day,code,board),g in d.groupby(['date','wind_code','board']):
        f=board+'_position';r={'date':day,'wind_code':code,'board':board,'members':len(g)}
        for n in (5,10,20):
            sub=g[g.ranks<=n]
            r[f'top{n}_oi']=sub[f].sum(min_count=n)
            r[f'top{n}_change_reported']=sub[f+'_increase'].sum(min_count=n)
        summaries.append(r)
    s=pd.DataFrame(summaries).merge(ff[['date','wind_code','oi','ret_1d_pct','oi_change']],on=['date','wind_code'],validate='many_to_one')
    for n in (5,10,20):s[f'top{n}_share_pct']=100*ratio(s[f'top{n}_oi'],s.oi)
    g=s.pivot(index=['date','wind_code'],columns='board',values=['top20_oi','top20_change_reported'])
    net=g['top20_oi']['long']-g['top20_oi']['short']
    s=s.merge(net.rename('top20_long_minus_short').reset_index(),on=['date','wind_code'])
    s=s.merge((g['top20_change_reported']['long']-g['top20_change_reported']['short']).rename('top20_net_member_change').reset_index(),on=['date','wind_code'])
    s=s.sort_values(['wind_code','board','date']);s['top20_list_net_change']=s.groupby(['wind_code','board']).top20_long_minus_short.diff()
    cal=calendar(API(True));before=dict(zip(cal[1:],cal));previous=s.groupby(['wind_code','board']).date.shift()
    s.loc[previous.ne(s.date.map(before)),'top20_list_net_change']=np.nan
    out('member_concentration',s,['date','wind_code','board'])
    current=ff[ff.date.eq(END)&ff.maturity_slot.eq(1)].wind_code
    window=ff[ff.wind_code.isin(current)&ff.date.ge('2026-11-20')][['date','product','wind_code','close','ret_1d_pct','oi','oi_change','volume','price_oi_quadrant']]
    for side in ('long','short'):
        z=s[s.board.eq(side)][['date','wind_code','top20_oi','top20_change_reported','top20_share_pct']].rename(columns={k:side+'_'+k for k in ['top20_oi','top20_change_reported','top20_share_pct']})
        window=window.merge(z,how='left',on=['date','wind_code'],validate='one_to_one')
    out('november_front_contracts_and_members',window,['product','date'])
    return d

def etfs():
    selection=info('etf_selection.json',{}).get('selected',[]);selected={x['wind_code']:x for x in selection}
    parts=[];proof=None;proof_sz=None
    for r in source('wsd',lambda a:a[0] in selected and a[1]==ETF_FIELDS and a[2]!=END):
        f=daily_with_latest(r)
        if f.empty:continue
        c=r['codes'][0];m=selected[c];f['index_code']=m['fund_trackindexcode'];f['name']=m['sec_name']
        f['selection_request_id']=m['request_id'];f['estimated_aum_cny']=f.unit_total*f.nav
        f['share_change_units']=f.unit_total.diff()
        f['estimated_net_creation_cny']=f.share_change_units*f.nav
        impact=ratio(f.nav,f.nav.shift())/ratio(f.nav_adj,f.nav_adj.shift())
        # Corporate-action discontinuities are withheld even when a split ratio is missing.
        explicit=(f.fund_splitratio.notna() & f.fund_splitratio.ne(1) & f.fund_splitratio.gt(0))
        jump=impact.sub(1).abs().gt(.03)
        f['flow_event_flag']=np.where(explicit|jump,'折算或净值跳变，申赎留空','')
        f.loc[explicit|jump|f.unit_total.le(0)|f.unit_total.shift().le(0)|f.nav.le(0),'estimated_net_creation_cny']=np.nan
        stale=f.date.eq(END)&(f.nav.eq(f.nav.shift())|f.unit_total.eq(f.unit_total.shift()))
        f.loc[stale,'flow_event_flag']='截止日份额或净值沿用上期值，源日期未确认'
        f.loc[stale,['estimated_net_creation_cny','share_change_units','estimated_aum_cny']]=np.nan
        if c=='510300.SH':proof=f.loc[f.date=='2026-11-06','unit_total'].iloc[0]
        if c=='159915.SZ':proof_sz=f.loc[f.date=='2026-09-30','unit_total'].iloc[0]
        for n in (5,20,60):f[f'flow_{n}d_cny']=f.estimated_net_creation_cny.rolling(n).sum()
        parts.append(f)
    panel=concat(parts)
    if panel.empty: return out(FILES[8],pd.DataFrame(columns=['date','wind_code','unit_total','nav','estimated_net_creation_cny']))
    verified=proof is not None and abs(proof/10000-4664028.77)<.02
    CHECKS['etf_share_unit']={'reference_sse_20261106_10000_units':4664028.77,'wind_unit_total':proof,'verified':bool(verified),'source':'https://star.sse.com.cn/assortment/fund/list/etfinfo/basic/index.shtml?FUNDID=510300'}
    on_exchange=20615471290-6016354
    CHECKS['etf_sz_unit']={'fund_total_including_off_exchange':20615471290,'off_exchange_units':6016354,'reference_exchange_units':on_exchange,'wind_unit_total':proof_sz,'verified':bool(proof_sz is not None and abs(proof_sz-on_exchange)<1),'source':'https://disc.static.szse.cn/download/disc/disk03/finalpage/2026-10-27/389cd524-d1e2-44e7-b44e-74a961aa94d1.PDF#page=12'}
    fields=['estimated_aum_cny','estimated_net_creation_cny',*[f'flow_{n}d_cny' for n in (5,20,60)]]
    for suffix,ok in [('.SH',verified),('.SZ',CHECKS['etf_sz_unit']['verified'])]:
        if not ok:panel.loc[panel.wind_code.str.endswith(suffix),fields]=np.nan
    dates=calendar(API(True));windows=pd.Index([d for d in dates if d>='2023-09-01'])
    # Cover the full fixed sample that was active on each date; late listings enter only on launch.
    groups=[]
    for ix,g in panel.groupby('index_code'):
        indexed=g[g.date.isin(windows)].groupby('date')
        agg=indexed.estimated_net_creation_cny.agg(['count','size','sum']).rename(columns={'count':'usable_etfs','size':'queried_etfs','sum':'estimated_net_creation_cny'})
        agg.loc[agg.usable_etfs.ne(agg.queried_etfs)|agg.usable_etfs.eq(0),'estimated_net_creation_cny']=np.nan
        agg['index_code']=ix
        for n in (5,20,60):agg[f'flow_{n}d_cny']=agg.estimated_net_creation_cny.rolling(n).sum()
        groups.append(agg.reset_index())
    cat=concat(groups)
    cat['flow_rank']=cat.groupby('date').estimated_net_creation_cny.rank(ascending=False,method='min')
    out('etf_index_flows',cat[cat.date>=START],['date','flow_rank'])
    return out(FILES[8],panel[panel.date>=START],['date','index_code','wind_code'])

def build():
    global ENTRIES
    ENTRIES=raw_entries()
    idx=indexes();ff,b=futures(idx);members(ff);etfs()
    from equity_build import build_equity
    build_equity(idx)
    from enhanced_build import build_enhanced
    build_enhanced(idx)
    from final_sources import index_minutes
    index_minutes()
    from pack_quality import finish
    finish()

if __name__=='__main__':build()
