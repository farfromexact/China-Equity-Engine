"""Standalone WindPy research export. Run with the licensed local WindPy Python.

    python -B fetch_wind_market_pack.py all
    python -B fetch_wind_market_pack.py build    # offline, uses existing receipts

All persistent output lives beside this file. Calls are serial and read-only.
"""
import argparse
import datetime as dt
import gzip
import hashlib
import json
import math
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROC = ROOT / 'process'
RAW = PROC / 'raw'
RAW.mkdir(parents=True, exist_ok=True)
sys.dont_write_bytecode = True
sys.stdout.reconfigure(encoding='utf-8',errors='backslashreplace')
sys.path.insert(0, str(PROC))
TZ = dt.timezone(dt.timedelta(hours=8))
def now():
    return dt.datetime.now(TZ).isoformat(timespec='seconds')

START, END, WARM = '2024-01-01', '2026-12-01', '2022-12-01'
INDICES = {'000001.SH':'上证综指','000016.SH':'上证50','000300.SH':'沪深300','000905.SH':'中证500','000852.SH':'中证1000','000688.SH':'科创50','399006.SZ':'创业板指'}
FUT = {'IF':'000300.SH','IH':'000016.SH','IC':'000905.SH','IM':'000852.SH'}
BLANK = 'Days=Trading;Fill=Blank'

def clean(value):
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [clean(item) for item in value]
    if isinstance(value,float) and (not math.isfinite(value) or abs(value)>1e100):
        return None
    return value

def receipt(method, args):
    return hashlib.sha256(json.dumps([method,*args],ensure_ascii=False).encode()).hexdigest()[:24]

def log(record):
    with (PROC/'api_calls.jsonl').open('a',encoding='utf-8') as stream:
        stream.write(json.dumps(record,ensure_ascii=False,default=str)+'\n')

def read_raw(key):
    with gzip.open(RAW/(key+'.json.gz'),'rt',encoding='utf-8') as stream:
        return json.load(stream)

class API:
    def __init__(self, offline=False):
        self.offline = offline
        self.exhausted={}
        if not offline:
            diary=PROC/'api_calls.jsonl'
            if diary.exists():
                for line in diary.read_text(encoding='utf8').splitlines():
                    rec=json.loads(line)
                    if rec.get('error')==-40522017 and rec['finished'][:10]==now()[:10]:self.exhausted[rec['method']]=rec['id']
            from WindPy import w
            self.w = w
            start = now()
            result = w.start(waitTime=15, showmenu=False)
            connected = bool(w.isconnected())
            log(dict(method='start',started=start,finished=now(),error=result.ErrorCode,connected=connected))
            print('WindPy connection',result.ErrorCode,connected,flush=True)
            if result.ErrorCode or not connected:
                raise RuntimeError(f'WindPy start {result.ErrorCode}: {result.Data}')

    def call(self, method, *args):
        key = receipt(method,args)
        path = RAW/(key+'.json.gz')
        if path.exists():
            saved=read_raw(key)
            if self.offline or saved['error']!=-40522017 or saved['finished'][:10]==now()[:10]:return saved
        if self.offline:
            return dict(error='not_collected',fields=[],codes=[],times=[],data=[],id=key,finished=None)
        if method in self.exhausted:
            return dict(error=-40522017,fields=[],codes=[],times=[],data=[['quota previously reported; request not sent']],id=key,finished=None)
        for attempt in (1,2):
            start = now()
            try:
                result = getattr(self.w,method)(*args)
                error = int(result.ErrorCode)
                out = dict(error=error,native_fields=[str(v) for v in (result.Fields or [])],fields=[str(v).lower() for v in (result.Fields or [])],
                           codes=[str(v).upper() for v in (result.Codes or [])],times=clean(result.Times or []),data=clean(result.Data or []))
            except Exception as exc:
                error = 'exception'
                out = dict(error=error,fields=[],codes=[],times=[],data=[str(exc)[:400]])
            out.update(id=key,started=start,finished=now(),method=method,args=args)
            if error==-40522017:self.exhausted[method]=key
            log(dict(id=key,method=method,args=args,started=start,finished=out['finished'],attempt=attempt,error=error,
                     message=str(out['data'])[:240] if error else None,fields=out['fields'],code_count=len(out['codes']),time_count=len(out['times'])))
            if error not in (-40520008,-40521009,'exception') or attempt==2:
                break
            time.sleep(1)
        temp = path.with_suffix('.part')
        with gzip.open(temp,'wt',encoding='utf-8',compresslevel=2) as stream:
            json.dump(out,stream,ensure_ascii=False,separators=(',',':'),allow_nan=False)
        temp.replace(path)
        return out

def records(raw):
    if raw['error'] or not raw['data'] or len(raw['data'])!=len(raw['fields']):
        return []
    return [dict(zip(raw['fields'],row)) for row in zip(*raw['data'],strict=True)]

def provenance(row,raw):
    row['request_id']=raw['id']; row['fetched_at_bjt']=raw['finished']
    return row

def calendar(api,start=WARM,end=END):
    raw=api.call('tdays', start,end,'')
    return [str(v)[:10] for v in raw['data'][0]] if not raw['error'] and raw['data'] else []

def early(api):
    days=calendar(api)
    print('Trading days (including warmup)',len(days),flush=True)
    for code in INDICES:
        fields='open,high,low,close,pre_close,volume,amt,pct_chg,turn,swing'
        result=api.call('wsd',code,fields,WARM,END,BLANK)
        print('index',code,result['error'],len(result['times']),flush=True)
        if result['error']:
            for field in fields.split(','):
                api.call('wsd',code,field,WARM,END,BLANK)
    for product in FUT:
        for start in (START,END):
            raw=api.call('wset','futurecc',f'startdate={start};enddate={END};wind_code={product}.CFE')
            print(product,start,raw['error'],len(records(raw)),raw['fields'],flush=True)
    probes=[('wset','futureoir','startdate=2026-11-23;enddate=2026-11-27;wind_code=IF2612.CFE;order_by=long;ranks=all'),
            ('wset','sectorconstituent','date=2026-12-01;sectorid=a001010100000000'),
            ('wset','indexconstituent','date=2026-12-01;windcode=000300.SH'),
            ('wset','sectorconstituent','date=2026-12-01;windcode=000300.SH'),
            ('wset','optionchain','date=2026-12-01;us_code=510050.SH;option_var=all;call_put=all'),
            ('wset','margintradingsize','startdate=2026-11-23;enddate=2026-11-27;exchange=all'),
            ('wsd','510300.SH','unit_total,nav,netasset_total,volume,amt','2026-11-23','2026-11-27',BLANK)]
    for method,*args in probes:
        raw=api.call(method,*args)
        print('probe',args[0],raw['error'],raw['fields'],[x[:1] if isinstance(x,list) else x for x in raw['data']][:18],flush=True)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage',nargs='?',default='all')
    stage=parser.parse_args().stage
    if stage in ('parquet','export-csv','export-workbook'):
        from parquet_baseline import build as parquet_build, export_csv
        if stage=='parquet':
            parquet_build()
        else:
            destination=ROOT/'exports'
            export_csv(destination)
            if stage=='export-workbook':
                from workbook import build as workbook_build
                workbook_build(source_root=destination,export_dir=destination)
        return
    if stage in ('tables','build','workbook'):
        if stage!='workbook':
            from market_build import build
            build()
            from parquet_baseline import build as parquet_build
            parquet_build()
        if stage!='tables':
            from workbook import build as workbook_build
            workbook_build()
        return
    api=API()
    if stage in ('early','all'):
        early(api)
    if stage!='early':
        from market_collect import collect
        collect(api,stage)
    if stage=='all':
        from market_build import build
        build()
        from parquet_baseline import build as parquet_build
        parquet_build()
        from workbook import build as workbook_build
        workbook_build()

if __name__=='__main__':
    sys.modules['fetch_wind_market_pack']=sys.modules[__name__]
    main()
