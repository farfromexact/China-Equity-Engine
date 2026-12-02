from market_collect import *
import pandas as pd

KEYWORDS=['金融机构净卖出','机构净卖出限制','净买入要求','窗口指导','机构股票减持','公募基金','保险资金','券商自营','ETF净赎回','国家队','监管限制']
ETF_FIELDS='unit_total,nav,nav_adj,netasset_total,volume,amt,fund_splitratio,close'
MFIELDS='mrg_long_bal,mrg_short_bal,mrg_long_amt,mrg_long_repay,mrg_short_vol,mrg_short_repay'
STOCK_CORE='trade_status,pct_chg,amt,close,high,low,adjfactor,maxupordown'
STOCK_MARGIN='mrg_long_bal,mrg_short_bal,mrg_long_amt,mrg_long_repay,mrg_short_vol,mrg_short_repay'
STYLE={'000300.SH':'in_csi300','000852.SH':'in_csi1000','000001.SH':'in_sse_composite','000016.SH':'in_sse50','000905.SH':'in_csi500','000688.SH':'in_star50','399006.SZ':'in_chinext'}
ANCHOR='2023-09-25'
LINKED={'000016.SH','000300.SH','000905.SH','000852.SH','000688.SH','399006.SZ','000510.CSI','000510.SH'}
RATE_CODES={'G0000887':'美国国债收益率2年','G0000891':'美国国债收益率10年','S0059749':'中债国债到期收益率10年'}

def jsave(name,data):
    p=PROC/name
    p.write_text(json.dumps(data,ensure_ascii=False,indent=2,default=str),encoding='utf-8')

def srows(r):
    if r['error'] or len(r['fields'])!=len(r['data']) or not r['data']: return []
    if any(len(c)!=len(r['codes']) for c in r['data']): raise ValueError('WSS shape '+r['id'])
    return [provenance(dict(wind_code=code,**{f:r['data'][j][i] for j,f in enumerate(r['fields'])}),r) for i,code in enumerate(r['codes'])]

def equity_directory(api,day):
    return records(api.call('wset','sectorconstituent',f'date={day};sectorid={SID_A}'))

def sec_indices(api,codes,level,day,field):
    vals=[]
    for batch in chunks(codes,2200):
        raw=api.call('wss',','.join(batch),field,f'industryType={level};tradeDate={day.replace("-","")}')
        vals.extend(srows(raw))
    return vals

def etf(api):
    raw=api.call('wset','sectorconstituent',f'date={END};sectorid=a201010b00000000')
    listed=[s['wind_code'] for s in records(raw) if str(s['wind_code']).endswith(('.SZ','.SH')) and 'ETF' in str(s['sec_name']).upper() and '联接' not in str(s['sec_name'])]
    from etf_discovery import exchange_codes
    exchange_pool=exchange_codes()
    codes=sorted(set(listed)|set(ETF_CANDIDATES)|set(exchange_pool))
    info=[]
    for batch in chunks(codes,400):
        info+=srows(api.call('wss',','.join(batch),'sec_name,fund_trackindexcode,fund_trackindexname,fund_setupdate,unit_total,nav', 'tradeDate=20261130'))
    match=[x for x in info if str(x.get('fund_trackindexcode','')).upper() in LINKED and 'ETF' in str(x.get('sec_name','')).upper()]
    for x in match:
        x['estimated_size_for_selection']=(x.get('unit_total') or 0)*(x.get('nav') or 0)
    top=[]
    for idx in sorted({x['fund_trackindexcode'] for x in match}):
        group=sorted((x for x in match if x['fund_trackindexcode']==idx),key=lambda x:-x['estimated_size_for_selection'])
        top.extend(group[:5])
    jsave('etf_selection.json',dict(catalog_count=len(listed),exchange_directory_count=len(exchange_pool),candidate_count=len(codes),matched=match,selected=top,selection_date='2026-11-30'))
    for x in top:
        a=max('2023-09-01',str(x.get('fund_setupdate') or START)[:10])
        history(api,x['wind_code'],ETF_FIELDS,a,END)
    print('ETF catalog',len(listed),'matched',len(match),'selected',len(top),flush=True)

def margin(api):
    for market in ['',';exchange=上海证券交易所',';exchange=深圳证券交易所',';exchange=北京证券交易所',';exchange=全部',';exchange=sh',';exchange=sz']:
        opt=f'startdate=2026-11-23;enddate=2026-11-27{market}'
        r=api.call('wset','margintradingsize',opt)
        print('margin table',market,r['error'],r['fields'],flush=True)
        if records(r):
            for batch in chunks([d for d in calendar(api) if d>='2023-11-01'],90):
                api.call('wset','margintradingsize',f'startdate={batch[0]};enddate={batch[-1]}{market}')
    for f in [*MFIELDS.split(','),'mrg_short_amt','mrg_short_repay_amt','mrg_short_repayvol','mrg_short_repayamt','indexcode_sw_2021','ma','up_num','down_num','flat_num','index_up_num','index_down_num','index_flat_num','index_limitup_num']:
        testcode='600000.SH' if f.startswith(('mrg','indexcode')) else '881001.WI'
        r=api.call('wsd',testcode,f,'2026-11-23','2026-11-27',BLANK)
        print('margin / breadth field',f,r['error'],str(r['data'])[:80],flush=True)
    for code in ['881001.WI','000985.CSI',*INDICES,'399001.SZ']:
        history(api,code,MFIELDS,'2023-11-01',END)

def months(days):
    group=defaultdict(list)
    for d in days: group[d[:7]].append(d)
    return sorted({val[-1] for val in group.values()})

def sectors(api):
    days=[d for d in calendar(api) if d>=ANCHOR]
    yearends=sorted(set([days[0],END]+[d for d in months(days) if d[5:7] in ('03','06','09','12')]))
    idx={1:set(),2:set()}
    for day in reversed(yearends):
        codes=sorted(x['wind_code'] for x in equity_directory(api,day))
        for level in (1,2):
            for field in ['indexcode_sw_2021','indexcode_sw']:
                grouped=sec_indices(api,codes,level,day,field)
                found={str(row[field]) for row in grouped if str(row[field]).endswith('.SI')}
                if found:
                    idx[level].update(found);break
    jsave('sector_indices.json',{k:sorted(s) for k,s in idx.items()})
    for level,codes in idx.items():
        for block in chunks(sorted(codes),220):
            api.call('wss',','.join(block),'sec_name','tradeDate=20261201')
        for code in sorted(codes):
            history(api,code,'close,pct_chg,amt,turn', '2023-12-01',END)
    print('SW counts',{k:len(v) for k,v in idx.items()},flush=True)

def news(api):
    finish=min(now()[:19].replace('T',' '),'2026-12-02 23:59:59')
    requests=[]
    for kw in KEYWORDS:
        r=api.call('wnd','000300.SH','2026-08-01 00:00:00',finish,'keyword='+kw)
        requests.append(dict(keyword=kw,id=r['id'],error=r['error'],message=str(r['data'][0])[:160] if r['error'] else None))
    jsave('policy_search.json',dict(as_of_bjt=finish,requested_end='2026-12-02',queries=requests))

def cross(api):
    xcodes=sorted(set(XASSETS)|{'KOSPI.GI','KOSPI.KS','KOSPI.KRX','KS200.GI','KS11.KS','KOSPI.KS','KOSPI.SEO'})
    checks=srows(api.call('wss',','.join(xcodes),'sec_name',''))
    jsave('cross_names.json',checks)
    for item in checks:
        c=item['wind_code']; name=str(item.get('sec_name') or '')
        if not name or '退市' in name or (c not in XASSETS and '综合' not in name and 'KOSPI'!=name.upper()): continue
        # Native market calendars, no carry through foreign holidays.
        history(api,c,'close','2023-10-01',END,BLANK)
    for c in RATE_CODES:
        api.call('edb',c,'2023-10-01',END,'')

def opt_directory(api,day,code):
    return api.call('wset','optionchain',f'date={day};us_code={code};option_var=all;call_put=all')

def options(api):
    days=[d for d in calendar(api) if d>=OPSTART]
    valid=[]
    for c in OPTIONS_UNDER:
        if any(records(opt_directory(api,d,c)) for d in [END,OPSTART,days[len(days)//2]]):
            valid.append(c)
    jsave('option_underlyings.json',valid)
    print('option underlyings',valid,flush=True)
    for under in valid:
        history(api,under,'close','2026-06-01',END)
    for day in reversed(days):
        for under in valid:
            chain=records(opt_directory(api,day,under))
            codes=sorted({str(x['option_code']).upper() for x in chain if str(x.get('us_code','')).upper()==under and x['first_tradedate'][:10]<=day<=x['last_tradedate'][:10]})
            if not codes: continue
            for batch in chunks(codes,650):
                params=f'tradeDate={day.replace("-","")};priceAdj=U;cycle=D'
                ss=api.call('wss',','.join(batch),'trade_status,'+OPT_FIELDS,params)
                if ss['error'] in (-40522006,-40522007):
                    api.call('wss',','.join(batch),OPT_FIELDS,params)
                if ss['error'] in (-40522017,-40522015): print('option request denied',ss['error'],flush=True)
        if day.endswith(('01','10','20')): print('option full chain',day,flush=True)

def equity(api,start=ANCHOR):
    days=[d for d in calendar(api) if d>=start]
    pivot='tradeDate=20261127;industryType=1;priceAdj=U;cycle=D'
    fields=[]
    for f in (STOCK_CORE+','+STOCK_MARGIN+',mrg_short_amt,mrg_short_repay_amt').split(','):
        test=api.call('wss','600000.SH',f,pivot)
        if not test['error'] and f in test['fields']: fields.append(f)
    for f in ['indexcode_sw_2021','indexcode_sw']:
        test=api.call('wss','600000.SH',f,pivot)
        if srows(test) and str(srows(test)[0].get(f)).endswith('.SI'):
            fields.append(f);break
    if not {'pct_chg','amt','close','trade_status'}<=set(fields): raise RuntimeError('Stock cross-section core fields unavailable')
    jsave('equity_fields.json',fields)
    # Exact dated lists include entrants, exits and code changes. Prefer recent study window first.
    for day in reversed(days):
        archive=PROC/'equity_days'/f'{day}.parquet'
        if archive.exists():
            old=pd.read_parquet(archive)
            missing=[(k,v) for k,v in STYLE.items() if v not in old]
            for key,col in missing:
                group={x['wind_code'] for x in records(api.call('wset','sectorconstituent',f'date={day};windcode={key}'))}
                old[col]=old.wind_code.isin(group) if group else None
            if missing:old.to_parquet(archive,index=False)
            continue
        members=equity_directory(api,day)
        codes=sorted(set(x['wind_code'] for x in members))
        if not codes:
            continue
        style={idx:{x['wind_code'] for x in records(api.call('wset','sectorconstituent',f'date={day};windcode={idx}'))} for idx in STYLE}
        frames=[]
        for batch in chunks(codes,2900):
            params=f'tradeDate={day.replace("-","")};priceAdj=U;cycle=D;industryType=1'
            allfields=','.join(fields)
            raw=api.call('wss',','.join(batch),allfields,params)
            if raw['error'] in (-40522006,-40522007):
                raw=api.call('wss',','.join(batch),STOCK_CORE+','+STOCK_MARGIN+',indexcode_sw',params)
            if raw['error'] in (-40522006,-40522007):
                raw=api.call('wss',','.join(batch),STOCK_CORE,params)
            if raw['error'] in (-40522017,-40522015,-40522013):
                print('equity bulk vendor restriction',raw['error'],day,flush=True);return
            if raw['error']:
                print('equity batch error',day,raw['error'],flush=True)
                continue
            rows=srows(raw)
            f=pd.DataFrame(rows)
            field=next((k for k in ['indexcode_sw_2021','indexcode_sw'] if k in raw['fields']),'indexcode_sw')
            f=f.rename(columns={field:'sw_l1'})
            sec=api.call('wss',','.join(batch),field,params.replace('industryType=1','industryType=2'))
            detail={x['wind_code']:x[field] for x in srows(sec)}
            f['sw_l2']=f.wind_code.map(detail); f['sw_l2_request_id']=sec['id'] if sec.get('finished') else None
            for key,col in STYLE.items():f[col]=f.wind_code.isin(style[key]) if style[key] else None
            frames.append(f)
        if frames:
            frame=pd.concat(frames,ignore_index=True);frame['date']=day;frame['universe_count']=len(codes)
            archive.parent.mkdir(exist_ok=True)
            frame.to_parquet(archive,index=False)
        if day[-2:] in ('01','10','20'): print('PIT stock universe',day,len(codes),flush=True)

def repair_bars(api):
    days=calendar(api)
    failed=[json.loads(s) for s in (PROC/'api_calls.jsonl').read_text(encoding='utf8').splitlines() if '"method": "wsi"' in s]
    for entry in failed:
        if entry['error']!=-40520007: continue
        c,f,a,b,o=entry['args']
        for block in chunks([d for d in days if a[:10]<=d<=b[:10]],3):
            api.call('wsi',c,f,block[0]+' 09:30:00',block[-1]+' 15:00:00',o+';TradingCalendar=CFFEX')

def supplement(api):
    from supplemental import supplemental
    supplemental(api)

def historical_stocks(api):
    from equity_history import fetch
    fetch(api)

def historical_series(api):
    from history_series import run
    run(api)

def final_sources(api):
    from final_sources import fetch
    fetch(api)

def fx_fixing(api):
    from fx_history import fetch
    fetch(api)

stages={'etf':etf,'margin':margin,'sectors':sectors,'equity_recent':lambda api:equity(api,'2026-11-23'),'options':options,'cross':cross,'news':news,'repair_bars':repair_bars,'supplement':supplement,'equity':historical_stocks,'history':historical_series,'final_sources':final_sources,'fx':fx_fixing}
