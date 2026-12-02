from bisect import bisect_left
from market_build import *

def dated_classifications():
    maps=defaultdict(dict)
    for r in source('wss',lambda a:a[1]=='indexcode_sw' and a[2].startswith('industryType=') and len(a[0].split(','))>50):
        attrs=dict(x.split('=',1) for x in r['args'][2].split(';'));d=attrs['tradeDate'];day=d[:4]+'-'+d[4:6]+'-'+d[6:]
        key=(int(attrs['industryType']),day)
        vals=r['data'][0]
        maps[key].update({c:(v,r['id']) for c,v in zip(r['codes'],vals) if isinstance(v,str) and v.endswith('.SI')})
    return {i:{d:pd.DataFrame(values,index=['industry','request_id']).T for (level,d),values in maps.items() if i==level} for i in (1,2)}

def add_sector_counts(output,f,day,maps):
    if f.empty:return
    f=f.assign(up=f.pct_chg.gt(0),down=f.pct_chg.lt(0))
    for level in (1,2):
        dated=maps[level];key=f'sw_l{level}'
        actual=f[key].copy() if key in f else pd.Series(index=f.index,dtype='object')
        if day in dated:actual=actual.combine_first(dated[day].industry.reindex(f.index))
        row=[]
        def counts(v):
            return f.groupby(v).agg(up_count=('up','sum'),down_count=('down','sum'),observed_members=('pct_chg','count'),member_turnover_cny=('amt','sum')).rename_axis('wind_code')
        if actual.notna().any():row.append(counts(actual))
        known=sorted(dated);pos=bisect_left(known,day)
        if actual.isna().any() and 0<pos<len(known) and known[pos]!=day:
            a,b=known[pos-1],known[pos]
            lhs=dated[a].industry.reindex(f.index);rhs=dated[b].industry.reindex(f.index)
            stable=lhs.where(lhs.eq(rhs)&lhs.notna()&rhs.notna())
            combined=actual.combine_first(stable)
            if stable[actual.isna()].notna().any():
                est=counts(combined).add_prefix('bracketed_')
                est['classification_left_date']=a;est['classification_right_date']=b
                row.append(est)
        if row:
            table=pd.concat(row,axis=1).rename_axis('wind_code').reset_index()
            table['date']=day;table['level']=level;output.append(table)
