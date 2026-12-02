from market_extra import *
import numpy as np

def sector_catalog(api):
    dirs={1:'a39901011g000000',2:'a39901011h000000'}
    data={}
    for level,sid in dirs.items():
        codes=set()
        for day in ['2024-01-02','2025-01-02','2026-01-05',END]:
            raw=api.call('wset','sectorconstituent',f'date={day};sectorid={sid}')
            codes.update(x['wind_code'] for x in records(raw) if str(x['wind_code']).endswith('.SI'))
        if not codes: return
        data[level]=sorted(codes)
        api.call('wss',','.join(sorted(codes)),'sec_name','tradeDate=20261201')
        for c in sorted(codes):history(api,c,'close,pct_chg,amt,turn','2023-12-01',END)
    jsave('sector_indices.json',data)

def validate_asof(api):
    under=json.loads((PROC/'option_underlyings.json').read_text(encoding='utf8'))
    spot_dates=[OPSTART,'2026-10-20',END]
    verified=[]
    for day in spot_dates:
        for u in under:
            rows=records(opt_directory(api,day,u))
            ref=api.call('wsd',u,'close',day,day,BLANK)
            spot=ref['data'][0][0] if not ref['error'] and ref['data'] else None
            if not rows or not spot:continue
            exp=min(row['last_tradedate'] for row in rows)
            eligible=[r for r in rows if r['last_tradedate']==exp and r['call_put']=='认购']
            if not eligible:continue
            code=min(eligible,key=lambda r:abs(r['strike_price']-spot))['option_code']
            raw=api.call('wsd',code,'close,volume,oi',day,day,BLANK)
            verified.append(dict(date=day,wind_code=code,id=raw['id'],error=raw['error']))
        for c in ['600000.SH','000001.SZ']:
            api.call('wsd',c,'close,pct_chg,amt,mrg_long_bal',day,day,BLANK)
    jsave('option_wsd_date_checks.json',verified)

def sample_books(api):
    # WST returns individual quote updates. Sample the nearest expiry ATM pair for each underlying/day.
    under=json.loads((PROC/'option_underlyings.json').read_text(encoding='utf8'))
    days=[d for d in calendar(api) if d>=OPSTART]
    for u in under:
        spot=api.call('wsd',u,'close','2026-06-01',END,BLANK)
        prices=dict(zip([str(d)[:10] for d in spot['times']],spot['data'][0])) if not spot['error'] else {}
        for day in reversed(days):
            rows=records(opt_directory(api,day,u));ref=prices.get(day)
            if not rows or not ref:continue
            exp=min(r['last_tradedate'] for r in rows);group=[r for r in rows if r['last_tradedate']==exp]
            lot=max(set(x['multiplier'] for x in group),key=lambda m:sum(r['multiplier']==m for r in group))
            pairs=defaultdict(dict)
            for x in group:
                if x['multiplier']==lot:pairs[x['strike_price']][x['call_put']]=x['option_code']
            paired=[k for k,v in pairs.items() if len(v)==2]
            if not paired:continue
            k=min(paired,key=lambda s:abs(s-ref))
            for code in pairs[k].values():
                raw=api.call('wst',code,'bid1,ask1,bsize1,asize1',day+' 14:59:00',day+' 15:00:00','')
                if raw['error'] in (-40522017,-40522015):return

def margin_routes(api):
    supported=','.join(['mrg_long_bal','mrg_short_bal','mrg_long_amt','mrg_long_repay','mrg_short_vol'])
    for code in ['881001.WI','000985.CSI',*INDICES,'399001.SZ']:
        history(api,code,supported,'2023-11-01',END)
    # Wind dataset selectors are retained in their native form. Use only returned, identified fields.
    probes=[('margintradingsize','exchange=全部A股'),('margintradingsize','exchange=沪深交易所'),('margintradingsize','exchange=SHSE'),('margintradingstatistics',''),('margintradinginfosh',''),('margintradinginfosz',''),('margintradinginfobse','')]
    for tab,selector in probes:
        suffix=';'+selector if selector else ''
        raw=api.call('wset',tab,'startdate=2026-11-23;enddate=2026-11-27'+suffix)
        if records(raw):
            print('margin table',tab,raw['fields'],flush=True)
            for days in chunks([d for d in calendar(api) if d>='2023-11-01'],60):
                api.call('wset',tab,f'startdate={days[0]};enddate={days[-1]}'+suffix)

def margin_series(stock):
    from market_build import source,table,concat
    parts=[]
    for r in source('wsd',lambda a:a[1]=='mrg_long_bal,mrg_short_bal,mrg_long_amt,mrg_long_repay,mrg_short_vol' and a[2]=='2023-11-01'):
        f=table(r)
        if f.empty or not f.mrg_long_bal.notna().any():continue
        # Expose exact Wind index coverage separately from the stock-only panel.
        f=f[f.date>=START].copy();f['scope']=r['codes'][0]+'_Wind';f['source']='Wind WSD 指数口径';parts.append(f.rename(columns={'fetched_at_bjt':'latest_fetch_bjt'}))
    for raw in source('wset',lambda a:a[0].startswith('margintrading') and 'startdate=2026-11-23;enddate=2026-11-27' not in a[1]):
        rows=records(raw)
        if rows:
            folder=PROC/'margin_routes';folder.mkdir(exist_ok=True)
            pd.DataFrame(rows).to_csv(folder/(raw['id']+'.csv'),index=False,encoding='utf-8-sig')
    return concat([stock,*parts]),parts

def final_date(api):
    from market_build import info
    codes=list(contracts(api))
    for c in codes:
        if c not in {x['wind_code'] for x in records(api.call('wset','futurecc',f'startdate={END};enddate={END};wind_code={c[:2]}.CFE'))}:continue
        api.call('wsd',c,FUT_FIELDS,END,END,BLANK)
        for side in ['long','short']:
            api.call('wset','futureoir',f'startdate={END};enddate={END};wind_code={c};order_by={side};ranks=all')
    for c in INDICES:
        api.call('wsd',c,'open,high,low,close,pre_close,volume,amt,pct_chg,turn,swing',END,END,BLANK)
    for x in info('etf_selection.json',{}).get('selected',[]):
        api.call('wsd',x['wind_code'],ETF_FIELDS,END,END,BLANK)

def supplemental(api):
    etf(api);sector_catalog(api);cross(api);margin_routes(api);validate_asof(api);sample_books(api);final_date(api)
