"""Read-only official WindPy adapter with per-run cache and durable native receipts."""
import datetime as dt
import gzip
import hashlib
import json
import os
from pathlib import Path
import sys
import sysconfig
import time

from equity_store import ROOT, PACK
sys.path.insert(0,str(PACK))
from fetch_wind_market_pack import clean, now, receipt


class Wind:
    def __init__(self, timing=None):
        self.timing = timing
        wind_dir=os.environ.get('WIND_PYTHON_DIR')
        if not wind_dir:
            path=Path.home()/'Wind'/'Wind.NET.Client'/'WindNET'/'x64'
            wind_dir=str(path) if (path/'WindPy.py').is_file() else None
        if wind_dir:
            sys.path.insert(0,wind_dir)
            if os.name=='nt' and Path(sys.prefix).resolve()==(ROOT/'.venv').resolve():
                # Official Windows WindPy opens this file to locate its native DLL.
                site_file=Path(sysconfig.get_path('purelib'))/'WindPy.pth'
                if not site_file.exists() and (Path(wind_dir)/'WindPy.dll').is_file():
                    site_file.write_text(str(Path(wind_dir).resolve())+'\n',encoding='mbcs')
        from WindPy import w
        self.w=w
        root=ROOT/'local'/'receipts'
        stamp=dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
        self.cache=root/(stamp.strftime('%Y%m%dT%H%M%S%f')+'-'+str(os.getpid()))
        self.cache.mkdir(parents=True,exist_ok=False)
        self.denied={}
        date_bjt=now()[:10]
        historical=PACK/'process'/'api_calls.jsonl'
        logs=([historical] if historical.exists() else [])+list(root.glob(date_bjt.replace('-','')+'*/calls.jsonl'))
        for log in logs:
            with log.open(encoding='utf-8') as stream:
                for line in stream:
                    entry=json.loads(line)
                    if entry.get('error')==-40522017 and entry.get('finished','')[:10]==date_bjt:
                        self.denied[entry['method']]=-40522017
        self.cached={}
        result=w.start(waitTime=15,showmenu=False)
        if result.ErrorCode or not w.isconnected():
            raise RuntimeError(f'WindPy connection failed: {result.ErrorCode}')

    def call(self,method,*args):
        identifier=receipt(method,args)
        if identifier in self.cached:
            if self.timing is not None:
                self.timing.wind[method]['cache_hits'] += 1
            return self.cached[identifier]
        if method in self.denied:
            if self.timing is not None:
                self.timing.wind[method]['suppressed'] += 1
            return dict(error=self.denied[method],codes=[],times=[],fields=[],data=[],id=None,finished=None)
        for attempt in (1,2):
            started=now()
            request = getattr(self.w, method)
            if self.timing is None:
                result = request(*args)
            else:
                with self.timing.sdk_call(method):
                    result = request(*args)
            row=dict(method=method,args=args,started=started,finished=now(),error=int(result.ErrorCode),
                fields=[str(f).lower() for f in (result.Fields or [])],native_fields=list(result.Fields or []),
                codes=[str(c).upper() for c in (result.Codes or [])],times=clean(result.Times or []),data=clean(result.Data or []))
            unique=hashlib.sha256((identifier+row['started']+str(attempt)+self.cache.name).encode()).hexdigest()[:24]
            row['id']=unique
            with gzip.open(self.cache/(unique+'.json.gz'),'wt',encoding='utf-8',compresslevel=2) as out:
                json.dump(row,out,ensure_ascii=False,allow_nan=False,default=str)
            with (self.cache/'calls.jsonl').open('a',encoding='utf-8') as out:
                out.write(json.dumps({k:row[k] for k in ('id','method','started','finished','error')}|{'attempt':attempt})+'\n')
            if row['error'] not in (-40520008,-40521009) or attempt==2:
                break
            time.sleep(1)
        if row['error']==-40522017 or (method=='wnd' and row['error']==-40522015):
            self.denied[method]=row['error']
        self.cached[identifier]=row
        return row
