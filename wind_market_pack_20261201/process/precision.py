from market_extra import *

def native_calendars(api):
    routes={'SPX.GI':['NYSE'],'NDX.GI':['NASDAQ','NYSE'],'VIX.GI':['CBOE','NYSE'],'N225.GI':['TSE','OSE'],'KS11.KS':['KRX','KSE'],'GC.CMX':['COMEX','CME'],'HG.CMX':['COMEX','CME'],'CL.NYM':['NYMEX','CME'],'USDX.FX':['ICE','NYBOT'],'USDCNH.FX':['FX','WeekDays'],'USDCNY.FX':['NIB']}
    accepted={}
    for code,cals in routes.items():
        for cal in cals:
            opts=BLANK+';TradingCalendar='+cal
            raw=api.call('wsd',code,'close','2023-10-01',END,opts)
            if raw['error'] or not raw['data'] or not any(v is not None for v in raw['data'][0]):continue
            t=api.call('tdays','2023-10-01',END,'TradingCalendar='+cal)
            if t['error'] or not t['data']:continue
            accepted[code]=dict(calendar=cal,quote_id=raw['id'],calendar_id=t['id']);break
    jsave('native_calendars.json',accepted)

def extra_stock_fields(api):
    candidates=['mrg_short_vol_repay','margin_saletradingamount','margin_salerepayamount','margin_sale_trading_amount','margin_sale_repay_amount']
    good=[]
    for f in candidates:
        r=api.call('wss','600000.SH,000001.SZ',f,'tradeDate=20261127;industryType=1;priceAdj=U;cycle=D')
        if not r['error'] and f in r['fields'] and any(v is not None for v in r['data'][0]):good.append(f)
    for code in ['881001.WI',*INDICES]:
        for field in ['tech_up_pct','tech_down_pct']:
            api.call('wsd',code,field,START,END,BLANK)
    jsave('extra_margin_fields.json',good)
    return good
