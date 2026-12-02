from history_series import *

EDB_MARGIN='M0075992'

def fetch(api):
    api.call('edb',EDB_MARGIN,'2023-11-01',END,'')
    native=info('native_calendars.json',{})
    if 'wsd' not in api.exhausted:
        for c in ['DR001.IB','DR007.IB','DR014.IB','R001.IB','R007.IB','R014.IB']:
            raw=api.call('wsd',c,'close','2023-10-01',END,BLANK+';TradingCalendar=NIB')
            frame=table(raw)
            if len(frame) and frame.close.notna().any():native[c]=dict(calendar='NIB',quote_id=raw['id'])
        for option in ['Days=Weekdays;Fill=Blank','Days=Alldays;Fill=Blank']:
            c='USDCNH.FX';raw=api.call('wsd',c,'open,high,low,close','2023-10-01',END,option)
            frame=table(raw)
            if frame.empty:continue
            obs=frame[frame.high.gt(frame.low)&frame.low.gt(0)&frame.close.notna()]
            if '2024-10-01' not in set(obs.date):continue
            close=api.call('wsd',c,'close','2023-10-01',END,option)
            if not close['error']:
                native[c]=dict(calendar=option.split(';')[0]+'，有效日内高低价',quote_id=close['id'],ohlc_id=raw['id']);break
        jsave('native_calendars.json',native)
    dates=calendar(api)
    for size,start in [(30,'2026-10-01'),(5,dates[-20])]:
        window=[d for d in dates if d>=start]
        for c in INDICES:
            for seq in chunks(window,12):
                api.call('wsi',c,'open,high,low,close,volume,amt',seq[0]+' 09:30:00',seq[-1]+' 15:00:00',f'BarSize={size};Fill=Blank')
    coverage=AN/'minute_coverage_by_contract_day.csv'
    if coverage.exists():
        missing=pd.read_csv(coverage)
        for (c,size),g in missing[missing.missing_count.gt(0)].groupby(['wind_code','bar_minutes']):
            period=sorted(g.date)
            probe=api.call('wsi',c,'close',period[-1]+' 09:30:00',period[-1]+' 15:00:00',f'BarSize={size};PriceAdj=U')
            if probe['error'] or not len(table(probe)):continue
            for seq in chunks(period,3):
                api.call('wsi',c,'open,high,low,close,volume,amt',seq[0]+' 09:30:00',seq[-1]+' 15:00:00',f'BarSize={size};PriceAdj=U')
    # Separate dated level-1 and level-2 stock classifications for days outside the WSS tranche.
    # Reuse the same original security lists and 'amt' date windows already present in the pack.
    cache=PROC/'stock_history_grids'
    for stored in sorted(cache.glob('*_amt.json'),reverse=True):
        if 'wsd' in api.exhausted:break
        first,last,_=stored.stem.split('_',2)
        days=[d for d in calendar(api) if first<=d<=last]
        codes=sorted({c for batch in json.loads(stored.read_text(encoding='utf8')) for c in batch['codes']})
        for level in (1,2):
            field='sw_l'+str(level);path=cache/(first+'_'+last+'_'+field+'.parquet')
            if path.exists():continue
            parts=[];meta=[]
            for raw,g in request_grids(api,codes,'indexcode_sw',days,240,BLANK+';industryType='+str(level)):
                valid=g.apply(lambda col:col.dropna().astype(str).str.endswith('.SI').any()).any()
                if not valid:continue
                parts.append(g);meta.append(dict(id=raw['id'],field='indexcode_sw',industryType=level,first=first,last=last,codes=raw['codes'],fetched=raw['finished']))
            if parts:
                pd.concat(parts,axis=1).to_parquet(path);path.with_suffix('.json').write_text(json.dumps(meta,ensure_ascii=False),encoding='utf8')
            if 'wsd' in api.exhausted:break
        if first>='2024-01-01':print('Historical SW membership',first,last,flush=True)

def edb_margin_data():
    raw=API(True).call('edb',EDB_MARGIN,'2023-11-01',END,'');f=table(raw)
    if f.empty:return pd.DataFrame()
    controls={
        '2024-01-05':{'SH_SZ':8733.07+7744.28,'SH_SZ_BJ':16490.01},
        '2024-01-19':{'SH_SZ':8593.59+7618.59,'SH_SZ_BJ':16224.11}}
    values=f.set_index('date').close
    scales=[v for v in (1,0.0001,0.00000001) if all(d in values.index and 0.99<=values.loc[d]*v/g['SH_SZ_BJ']<=1.01 for d,g in controls.items())]
    errors={d:{k:(float(values.get(d))*scales[0]-n) for k,n in record.items()} for d,record in controls.items()} if len(scales)==1 else {}
    stats=dict(indicator=EDB_MARGIN,raw_check_dates={d:dict(wind=values.get(d),**v) for d,v in controls.items()},units_to_100m_cny=scales,
        difference_in_100m_cny=errors,scope_note='Wind市场指标。与公开三市合计更接近，存在数百万元差异；保留供应商口径。',request_id=raw['id'],
        issuer_code_reference='https://www.cfachina.org/servicesupport/analygarden/jrl/fxszh6/202311/P020231109484614585882.pdf#page=32',
        independent_checks=['https://www.stcn.com/article/detail/1085434.html','https://www.stcn.com/article/detail/1098854.html'])
    jsave('market_margin_identity.json',stats)
    if len(scales)!=1:return pd.DataFrame()
    scale=scales[0];days=calendar(API(True));f=f[f.date.isin(days)&f.date.ge(START)&f.close.notna()].copy()
    if raw['finished'][:10]==END:f=f[f.date<END]
    f['scope']='EDB_'+EDB_MARGIN;f['source']='Wind EDB 市场融资融券余额合计'
    f['wind_edb_code']=EDB_MARGIN;f['margin_combined_edb_raw']=f.close;f['margin_combined_cny']=f.close*scale*1e8
    f['amount_unit_multiplier_to_cny']=scale*1e8;f['latest_fetch_bjt']=raw['finished']
    return f[['date','scope','source','wind_edb_code','margin_combined_edb_raw','margin_combined_cny','amount_unit_multiplier_to_cny','request_id','latest_fetch_bjt']]

def index_minutes():
    for size in [5,30]:
        parts=[]
        for raw in source('wsi',lambda a:a[0] in INDICES and a[1]=='open,high,low,close,volume,amt' and f'BarSize={size};' in a[4]):
            f=table(raw)
            if len(f):
                f['timestamp_bjt']=[s[:19]+'+08:00' for s in raw['times']]
                parts.append(f)
        if parts:
            f=concat(parts)
            if f.duplicated(['timestamp_bjt','wind_code']).any():raise ValueError('Duplicate index minute')
            out(f'index_intraday_{size}m',f,['timestamp_bjt','wind_code'])
