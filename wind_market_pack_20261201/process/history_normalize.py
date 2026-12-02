"""Reconstruct day-level stock files from WSD grids while preserving field-specific provenance."""
from market_build import *

def export_dates():
    source_dir=PROC/'stock_history_grids'
    target=PROC/'history_equity_days';target.mkdir(exist_ok=True)
    if not source_dir.exists():return {}
    blocks=defaultdict(list)
    for p in sorted(source_dir.glob('*.parquet')):
        if not p.with_suffix('.json').exists():continue
        first,last,field=p.stem.split('_',2);blocks[(first,last)].append((field,p))
    catalogs={};styles={};life=info('equity_universe.json',{}).get('listing_fields',[])
    for raw in source('wset',lambda a:a[0] in ('sectorconstituent','indexconstituent')):
        meta=dict(i.split('=',1) for i in raw['args'][1].split(';'))
        if not meta.get('date') or (meta.get('sectorid')!=SID_A and meta.get('windcode') not in STYLE):continue
        cs={v['wind_code'] for v in records(raw)}
        if cs:
            if meta.get('sectorid')==SID_A:catalogs[meta['date']]=cs
            elif 'windcode' in meta:styles[(meta['date'],meta['windcode'])]=cs
    listed={r['wind_code']:(str(r.get('ipo_date') or '')[:10],str(r.get('delist_date') or '')[:10]) for r in life}
    dates=calendar(API(True));outputs={}
    levels=info('sector_indices.json',{})
    progress=info('history_partition_build.json',{})
    for (first,last),fields in blocks.items():
        if not {'amt','pct_chg'}.issubset(k for k,p in fields):continue
        key_id=first+'_'+last
        fingerprint=hashlib.sha256(json.dumps([(p.name,p.stat().st_size,p.with_suffix('.json').stat().st_mtime_ns) for _,p in sorted(fields)]).encode()).hexdigest()
        done=progress.get(key_id,{})
        if done.get('fingerprint')==fingerprint and all((target/(day+'.parquet')).exists() for day in done['dates']):
            outputs.update({day:target/(day+'.parquet') for day in done['dates']});continue
        frames={};receipt_maps={};clock_maps={}
        for field,p in fields:
            frames[field]=pd.read_parquet(p)
            records_=json.loads(p.with_suffix('.json').read_text(encoding='utf8'))
            receipt_maps[field]={c:item['id'] for item in records_ for c in item['codes']}
            clock_maps[field]={c:item['fetched'] for item in records_ for c in item['codes']}
        built=[]
        for day in (d for d in dates if first<=d<=last):
            if (PROC/'equity_days'/(day+'.parquet')).exists():continue
            if day in catalogs:codes=sorted(catalogs[day]);basis='Wind逐日成分'
            else:
                lower=[k for k in catalogs if k<=day];upper=[k for k in catalogs if k>=day]
                nearby=(catalogs[max(lower)] if lower else set())|(catalogs[min(upper)] if upper else set())
                codes=sorted(c for c,(a,b) in listed.items() if (('1990'<=a<=day) or (a<'1990' and c in nearby)) and (b<'1990' or b>=day));basis='历次Wind名单并集与上市退市日重建'
            f=pd.DataFrame({'wind_code':codes},index=codes)
            for field,grid in frames.items():
                if day not in grid.index:continue
                f[field]=grid.loc[day].reindex(codes)
                f[field+'_request_id']=f.wind_code.map(receipt_maps[field])
            if 'amt' not in f or 'pct_chg' not in f or not f.amt.notna().any():continue
            if 'indexcode_sw' in f:
                for level in (1,2):
                    key='sw_l'+str(level)
                    if key not in f:
                        mask=f.indexcode_sw.isin(levels.get(str(level),[]))
                        if mask.any():f[key]=f.indexcode_sw.where(mask);f[key+'_request_id']=f.indexcode_sw_request_id.where(mask)
            f['request_id']=f.pct_chg_request_id
            f['fetched_at_bjt']=f.wind_code.map(clock_maps['pct_chg'])
            f['date']=day;f['universe_count']=len(codes);f['universe_basis']=basis;f['quote_method']='WSD'
            for ix,col in STYLE.items():f[col]=f.wind_code.isin(styles[(day,ix)]) if (day,ix) in styles else None
            p=target/(day+'.parquet');temp=p.with_suffix('.part');f.to_parquet(temp,index=False);temp.replace(p);outputs[day]=p;built.append(day)
        progress[key_id]=dict(fingerprint=fingerprint,dates=built)
        jsave('history_partition_build.json',progress)
    return outputs
