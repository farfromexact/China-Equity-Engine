"""Recover dated A-share coverage from Wind historical lists and listing intervals."""
from market_extra import *

def fetch(api):
    from market_build import raw_entries,info
    from precision import native_calendars, extra_stock_fields
    # Re-import the callable so an offline rerun uses the archived exchange directories.
    from etf_discovery import exchange_codes
    if exchange_codes():
        import importlib,market_extra
        importlib.reload(market_extra).etf(api)
    native_calendars(api)
    extras=extra_stock_fields(api)
    catalogs={};styles={};prior_codes={}
    for e in raw_entries():
        if e['method']!='wset' or e['error'] or e['args'][0] not in ('sectorconstituent','indexconstituent'):continue
        opt=dict(s.split('=',1) for s in e['args'][1].split(';'));day=opt['date'];rows=records(read_raw(e['id']))
        if opt.get('sectorid')==SID_A and rows:
            catalogs[day]={s['wind_code'] for s in rows};prior_codes.update({s['wind_code']:s['old_wind_code'] for s in rows if s.get('old_wind_code')})
        if opt.get('windcode') in STYLE and rows:styles[(day,opt['windcode'])]={s['wind_code'] for s in rows}
    if not catalogs:raise RuntimeError('No Wind A-share membership snapshots')
    universe=sorted(set.union(*catalogs.values()))
    info_rows=[]
    for batch in chunks(universe,1200):info_rows+=srows(api.call('wss',','.join(batch),'ipo_date,delist_date,sec_name',''))
    dates={r['wind_code']:(str(r.get('ipo_date') or '')[:10],str(r.get('delist_date') or '')[:10]) for r in info_rows}
    jsave('equity_universe.json',dict(snapshots={d:len(v) for d,v in catalogs.items()},union_count=len(universe),old_code_map=prior_codes,listing_fields=info_rows))
    fields=info('equity_fields.json',STOCK_CORE.split(','))
    fields=list(dict.fromkeys(fields+['mkt_cap_ard']+extras))
    sector=next((f for f in fields if f.startswith('indexcode_sw')),None)
    days=[d for d in calendar(api) if d>=ANCHOR]
    output=PROC/'equity_days';output.mkdir(exist_ok=True)
    for day in reversed(days):
        if 'wss' in api.exhausted:print('WSS quota',day,flush=True);return
        archive=output/(day+'.parquet')
        exact=day in catalogs
        if archive.exists():
            old=pd.read_parquet(archive)
            if 'universe_basis' in old:continue
            old['universe_basis']='Wind逐日成分';old['universe_expected']=old.universe_count
            for ix,col in STYLE.items():
                if (day,ix) in styles:old[col]=old.wind_code.isin(styles[(day,ix)])
            caps=[]
            for batch in chunks(old.wind_code,2900):
                caps+=srows(api.call('wss',','.join(batch),','.join(['mkt_cap_ard']+extras),f'tradeDate={day.replace("-","")};priceAdj=U;cycle=D;industryType=1'))
            for extra in ['mkt_cap_ard']+extras:old[extra]=old.wind_code.map({r['wind_code']:r.get(extra) for r in caps})
            old.to_parquet(archive,index=False);continue
        if exact:codes=sorted(catalogs[day])
        else:
            # Include firms actually present in a bounding dated list when a static listing date is absent.
            bounds=[x for x in sorted(catalogs) if x<=day];upper=[x for x in sorted(catalogs) if x>=day]
            adjacent=(catalogs[bounds[-1]] if bounds else set())|(catalogs[upper[0]] if upper else set())
            codes=[]
            for code in universe:
                start,end=dates.get(code,('',''))
                if (start>= '1990' and start<=day or (start<'1990' and code in adjacent)) and (not end or end<'1990' or end>=day):codes.append(code)
        frames=[]
        for batch in chunks(codes,2900):
            params=f'tradeDate={day.replace("-","")};priceAdj=U;cycle=D;industryType=1'
            raw=api.call('wss',','.join(batch),','.join(fields),params)
            if raw['error']==-40522017:return
            if raw['error']:print('historical stock batch',day,raw['error'],flush=True);continue
            f=pd.DataFrame(srows(raw))
            if f.empty:continue
            if sector:
                f=f.rename(columns={sector:'sw_l1'})
                sec=api.call('wss',','.join(batch),sector,params.replace('industryType=1','industryType=2'))
                f['sw_l2']=f.wind_code.map({x['wind_code']:x[sector] for x in srows(sec)});f['sw_l2_request_id']=sec['id'] if sec.get('finished') else None
            for ix,col in STYLE.items():f[col]=f.wind_code.isin(styles[(day,ix)]) if (day,ix) in styles else None
            frames.append(f)
        if frames:
            f=pd.concat(frames,ignore_index=True);f['date']=day;f['universe_count']=len(codes)
            f['universe_basis']='Wind逐日成分' if exact else '历次Wind名单并集与上市退市日重建'
            f['universe_expected']=len(codes) if exact else None
            tmp=archive.with_suffix('.part');f.to_parquet(tmp,index=False);tmp.replace(archive)
        if day.endswith(('01','15')):print('stock history',day,len(codes),flush=True)
