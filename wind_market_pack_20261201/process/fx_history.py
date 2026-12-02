"""Actual 16:30 CFETS bars, independently timestamped from the 24h global FX close."""
from market_build import *

def fetch(api):
    code='USDCNY.IB';opt='BarSize=30;Fill=Blank';field='open,high,low,close'
    last=api.call('wsi',code,field,'2026-11-23 09:30:00','2026-11-30 16:30:00',opt)
    f=table(last)
    if f.empty or not any(s[11:19]=='16:30:00' for s in last['times']):
        print('CFETS 16:30 bar unavailable',last['error'],flush=True);return
    t=api.call('tdays','2023-10-01',END,'TradingCalendar=NIB')
    days=[v[:10] for v in t['data'][0]] if not t['error'] else [d for d in calendar(api) if d>='2023-10-01']
    for group in chunks(days,18):
        api.call('wsi',code,field,group[0]+' 09:30:00',group[-1]+' 16:30:00',opt)

def cfets():
    parts=[]
    for raw in source('wsi',lambda a:a[0]=='USDCNY.IB' and a[1]=='open,high,low,close'):
        f=table(raw)
        if f.empty:continue
        f['mark_timestamp_bjt']=[t[:19]+'+08:00' for t in raw['times']]
        valid=f.mark_timestamp_bjt.str[11:19].eq('16:30:00')&f.close.gt(0)&f.high.ge(f.close)&f.low.le(f.close)
        if raw['finished'][:10]==END:valid &= f.mark_timestamp_bjt.str[:19].le(raw['finished'][:19])
        parts.append(f[valid])
    f=concat(parts)
    if f.empty:return f
    if f.groupby('date').close.nunique().gt(1).any():raise ValueError('CFETS overlapping bar mismatch')
    f=f.sort_values('fetched_at_bjt').drop_duplicates('date',keep='last').sort_values('date')
    f['asset_type']='fx';f['asset_name']='美元兑人民币（CFETS 16:30分钟线收盘观测）'
    f['asof_alignment']='next_A_session';f['endpoint']='wsi';f['calendar']='CFETS 16:30 WSI 实际观测'
    return f[['date','wind_code','close','request_id','fetched_at_bjt','mark_timestamp_bjt','asset_type','asset_name','asof_alignment','endpoint','calendar']]
