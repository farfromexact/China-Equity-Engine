"""Serial requests and dataset-specific chunk plans. Reuses immutable raw receipts."""
from fetch_wind_market_pack import *
from collections import defaultdict
from itertools import islice

MEMBER_START='2025-12-02'
OPSTART='2026-09-01'
SID_A='a001010100000000'
ETF_CANDIDATES={'510050.SH':'000016.SH','510100.SH':'000016.SH','510300.SH':'000300.SH','510310.SH':'000300.SH','510330.SH':'000300.SH','159919.SZ':'000300.SH','159925.SZ':'000300.SH','510500.SH':'000905.SH','510510.SH':'000905.SH','159922.SZ':'000905.SH','512100.SH':'000852.SH','560010.SH':'000852.SH','159845.SZ':'000852.SH','159633.SZ':'000852.SH','159915.SZ':'399006.SZ','159949.SZ':'399006.SZ','588000.SH':'000688.SH','588080.SH':'000688.SH','588050.SH':'000688.SH','588090.SH':'000688.SH','159338.SZ':'000510.SH','563360.SH':'000510.SH'}
OPTIONS_UNDER=['000016.SH','000300.SH','000852.SH','000905.SH','510050.SH','510300.SH','159919.SZ','510500.SH','159922.SZ','159915.SZ','588000.SH','588080.SH','159901.SZ','159781.SZ','159845.SZ','512100.SH','563300.SH','159338.SZ']
XASSETS={'USDCNY.FX':('美元兑人民币在岸','fx'),'USDCNH.FX':('美元兑人民币离岸','fx'),'USDX.FX':('美元指数','index'),'VIX.GI':('VIX','vol'),'SPX.GI':('标普500','index'),'NDX.GI':('纳斯达克100','index'),'N225.GI':('日经225','index'),'KS11.GI':('韩国KOSPI','index'),'GC.CMX':('COMEX黄金连续','continuous'),'HG.CMX':('COMEX铜连续','continuous'),'CL.NYM':('NYMEX WTI原油连续','continuous'),**{v+'.IB':(v,'rate') for v in ['DR001','DR007','DR014','R001','R007','R014']},**{v:(n,'rate') for v,n in [('204001.SH','GC001'),('204007.SH','GC007'),('204014.SH','GC014'),('131810.SZ','R-001'),('131801.SZ','R-007'),('131802.SZ','R-014')]}}
EDB={'M1001646':'美国国债收益率:2年','M1001654':'美国国债收益率:10年','S0059749':'中债国债到期收益率:10年'}
FUT_FIELDS='open,high,low,close,settle,pre_settle,pre_close,volume,amt,oi'
BAR_FIELDS='open,high,low,close,volume,amt,oi'
OPT_FIELDS='close,volume,oi,us_impliedvol,delta,gamma,vega,theta'
OPT_BOOK='bid1,ask1'

def chunks(values,n):
    seq=iter(values)
    while part:=list(islice(seq,n)):
        yield part

def contracts(api):
    bycode={}
    for product in FUT:
        raw=api.call('wset','futurecc',f'startdate={START};enddate={END};wind_code={product}.CFE')
        for row in records(raw):
            code=str(row['wind_code']).upper()
            if not re.fullmatch(product+r'\d{4}\.CFE',code): raise ValueError(code)
            bycode[code]=provenance(row,raw)
    return bycode

def history(api,code,fields,start,end,options=BLANK):
    raw=api.call('wsd',code,fields,start,end,options)
    if raw['error'] in (-40522006,-40522007,-40522005) and ',' in fields:
        return [api.call('wsd',code,f,start,end,options) for f in fields.split(',')]
    return [raw]

def derivatives(api):
    c=contracts(api); days=calendar(api); bars5=days[-20]
    last=sorted(c,key=lambda code: (c[code]['last_trade_date'],code),reverse=True)
    for i,code in enumerate(last):
        meta=c[code]; a=max(START,meta['contract_issue_date'][:10]); b=min(END,meta['last_trade_date'][:10])
        history(api,code,FUT_FIELDS,a,b)
        if i%30==0: print('futures daily',i+1,len(c),flush=True)
    for code in last:
        m=c[code]; first=m['contract_issue_date'][:10]; lastday=m['last_trade_date'][:10]
        for size,start in [(30,'2026-10-01'),(5,bars5)]:
            window=[d for d in days if max(first,start)<=d<=min(lastday,END)]
            for group in chunks(window,12):
                raw=api.call('wsi',code,BAR_FIELDS,group[0]+' 09:30:00',group[-1]+' 15:00:00',f'BarSize={size};Fill=Blank')
                if raw['error'] in (-40522006,-40522005):
                    api.call('wsi',code,'open,high,low,close,volume,amt',group[0]+' 09:30:00',group[-1]+' 15:00:00',f'BarSize={size};Fill=Blank')
    for i,code in enumerate(last):
        m=c[code]; a=max(MEMBER_START,m['contract_issue_date'][:10]); b=min(END,m['last_trade_date'][:10])
        if a>b: continue
        group=[d for d in days if a<=d<=b]
        for part in chunks(group,35):
            for side in ('long','short'):
                raw=api.call('wset','futureoir',f'startdate={part[0]};enddate={part[-1]};wind_code={code};order_by={side};ranks=all')
        if i%12==0: print('member ranks',code,flush=True)

def probes(api):
    small=('2026-11-23','2026-11-27')
    def test(method,*args):
        r=api.call(method,*args)
        vals=[str(z[:2])[:80] if isinstance(z,list) else str(z)[:80] for z in r['data'][:18]]
        print('TEST',args[:2],r['error'],r['fields'][:18],vals,flush=True)
    for f in ['fund_trackindexcode','fund_trackindexname','fund_fundscale','fund_investtype','fund_setupdate','sec_name']:
        test('wss','510050.SH,510300.SH',f,'tradeDate=20261201')
    for f in ['unit_total','nav','netasset_total','fund_etfscale','fund_etfunit','fund_splitratio','unit_nav','volume','amt','adjfactor','nav_adj']:
        test('wsd','510300.SH',f,*small,BLANK)
    for f in ['indexcode_sw','industry_sw','indexcode_sw2021','industry_sw_2021','mkt_cap_ard','maxupordown','trade_status','margin_balance','margin_lendingbalance','mrg_long_bal','mrg_short_bal','mrg_long_amt','mrg_long_repay','mrg_short_vol','mrg_short_repay_vol']:
        test('wsd','600000.SH',f,*small,BLANK+';industryType=1')
    for exc in ['sse','szse','bse','all']:
        test('wset','margintradingsize',f'startdate={small[0]};enddate={small[1]};exchange={exc}')
    for sid in ['a201010100000000','a201010000000000']:
        test('wset','sectorconstituent',f'date={END};sectorid={sid}')
    for f in ['sec_name','riskfreerate']:
        test('wss',','.join(['USDX.FX','VIX.GI','SPX.GI','NDX.GI','N225.GI','KS11.GI','GC.CMX','HG.CMX','CL.NYM']),f,'')
    for f in ['sec_name','indexcode_sw','industry_sw']:
        test('wss','600000.SH,000001.SZ',f,'industryType=2;tradeDate=20261201')
    for code in ['IO2612-C-4000.CFE','510050.SH']:
        if code.endswith('.CFE'):
            chain=records(api.call('wset','optionchain',f'date={END};us_code=000300.SH;option_var=all;call_put=all'))
            if not chain: continue
            code=chain[len(chain)//2]['option_code']
        for f in ([OPT_FIELDS,'us_impliedvol','delta','bid1','ask1','close'] if code.endswith('.CFE') else ['open,high,low,close,volume,amt']):
            test('wsd',code,f,*small,BLANK)
    for code in EDB:
        test('edb',code,*small,'')
    test('wnd','000300.SH','2026-11-30 00:00:00','2026-12-01 14:59:59','')
    for f in ['M1001646','M1001654','S0059749']:
        test('wss',f,'sec_name','')

def collect(api,stage):
    if ',' in stage:
        for part in stage.split(','): collect(api,part)
        return
    stages={'derivatives':derivatives,'probes':probes}
    if stage=='all' or stage not in stages:
        from market_extra import stages as extra
        stages.update(extra)
    for name,func in stages.items():
        if stage in ('all',name):
            print('STAGE',name,flush=True);func(api)
    if stage!='all' and stage not in stages: raise ValueError(stage)
