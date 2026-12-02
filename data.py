"""Manual A-share Wind collector. Run 'data.cmd go' from China-Equity-Engine."""
import argparse
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from equity_store import BASE, PACK, ROOT, Store, digest, publication_lock, read_json
from equity_collect import Source, INDICES, OPT_FIELDS
from equity_wind import Wind
import equity_features as features
from equity_publish import GitError, publish, sync_main
from equity_screen import validate_screen

TZ=timezone(timedelta(hours=8))
MODS=('index_daily','stock_daily','market_breadth','sector_rotation','futures_daily','futures_basis_spread',
      'futures_intraday_30m','futures_intraday_5m','analysis/index_intraday_30m','analysis/index_intraday_5m',
      'cffex_member_positions','etf_flow','margin_financing','options_surface','cross_asset','policy_news')
LATE={'cffex_member_positions','etf_flow','margin_financing','cross_asset','policy_news'}
TWO=['date','wind_code']


def read_days(api,start,end):
    if start>end:return []
    raw=api.call('tdays',start,end,'')
    if raw['error'] or not raw['data']:raise RuntimeError(f'Wind trading calendar unavailable: {raw["error"]}')
    return sorted({str(v)[:10] for v in raw['data'][0] if start<=str(v)[:10]<=end})


def disclosure_window(stamp):
    phase='after_close' if stamp.hour>=15 else 'before_close'
    return f'{stamp.date().isoformat()}/{phase}'


def plan(store,days,through,only=None,one_day=None,*,window=None,retry_pending=False):
    selected=set(only or MODS)
    work={}
    def add(day,module,why):
        if module in selected and day<=through and (not one_day or one_day==day):
            state=store.status(module,day)
            if window and not retry_pending:
                if state.get('status')=='unavailable':
                    return
                if state.get('status')=='deferred' and state.get('checked_window_bjt')==window:
                    return
            work.setdefault(day,{})[module]=why
    for day in sorted(set(days)):
        if day<store.cutoff and day!=one_day:continue
        for module in MODS:
            st=store.status(module,day)
            if st.get('status') in ('partial','deferred','unavailable'):
                add(day,module,st['status']);continue
            if st.get('status') in ('complete','no_observations'):
                if (module=='stock_daily' and day>store.cutoff and st.get('path') and
                        store.meta['modules'][module].get('wss_quote_extension') and
                        st.get('observed',{}).get('wss_quote_request_id',0)<st['rows']):
                    add(day,module,'补远端已定义的逐股行情字段')
                continue
            if day==store.cutoff and module in LATE:
                add(day,module,'基线末日部分字段晚披露或无资讯授权');continue
            if not store.path(module,day):add(day,module,'缺少该日分区')
    for module,entries in store.state['modules'].items():
        for day,st in entries.items():
            if st.get('status') in ('partial','deferred','unavailable'):add(day,module,st['status'])
    return {day:{m:row[m] for m in MODS if m in row} for day,row in sorted(work.items())}


def append(old,new,keys):
    if not len(old):return new
    if not len(new):return old
    if old.duplicated(keys).any() or new.duplicated(keys).any():raise ValueError('Duplicate source key')
    return new.set_index(keys).combine_first(old.set_index(keys)).reset_index()


def run_module(module,src):
    store,d=src.store,src.d
    old=store.frame(module,d)
    keys=TWO
    reason=''
    status='complete'
    replace=False
    if module=='index_daily':
        f=src.indices()
        f=append(old,f,TWO)
        if len(f):f=features.idx_daily(store,d,f)
        if len(f)!=len(INDICES):status='partial'
    elif module=='stock_daily':
        full_universe = len(old) and store.status(module,d).get('status')=='complete'
        f = pd.DataFrame() if full_universe else src.stock()
        current = append(old,f,TWO)
        if len(current) and len(current)<current.universe_expected.max():
            status='partial'
        extension = store.meta['modules'][module].get('wss_quote_extension')
        if len(current) and d>store.cutoff and extension:
            known = current.get('wss_quote_request_id',pd.Series(None,index=current.index,dtype=object))
            needed = current.loc[known.isna(),'wind_code']
            if len(needed):
                patch = src.stock_quotes(needed,extension['fields'])
                f = append(f,patch,TWO)
                if len(patch)<len(needed):
                    status='partial'
                    reason=f'逐股行情补列已取得 {len(patch)}/{len(needed)} 个待补证券'
    elif module=='market_breadth':
        stocks=store.frame('stock_daily',d);f=features.breadth(store,d,stocks) if len(stocks) else pd.DataFrame();keys=['date','scope']
        if store.status('stock_daily',d).get('status')=='partial':status='partial'
    elif module=='sector_rotation':
        f=src.sectors()
        if len(f):f=features.sector(store,d,f,store.frame('stock_daily',d))
        keys=['date','level','wind_code']
    elif module=='futures_daily':
        f=src.futures()
        f=append(old,f,TWO)
        if len(f):f=features.futures(store,d,f)
        if len(f)!=len(src.contracts()) or len(f)<16:status='partial'
    elif module=='futures_basis_spread':
        fut=store.frame('futures_daily',d);f=features.basis(store,d,fut) if len(fut) else pd.DataFrame()
        if len(f) and (f.spot_close.isna().any() or store.status('futures_daily',d).get('status')=='partial'):status='partial'
    elif 'intraday' in module:
        cash=module.startswith('analysis/');size=30 if module.endswith('30m') else 5
        keys=['timestamp_bjt','wind_code'];f=src.minutes(size,cash)
        current=append(old,f,keys)
        expected=(len(INDICES) if cash else len(src.contracts()))*(240//size)
        if len(current)<expected:status='partial';reason=f'{len(current)} of {expected} source bars'
        if not len(f) and expected and len(current)==expected:store.mark(module,d,'complete');return 0
    elif module=='cffex_member_positions':
        keys=['date','wind_code','board','ranks'];f=src.members()
        if len(f):f=features.member_features(store,d,append(old,f,keys));replace=True
        # Some non-reportable contracts have no board. Failed API calls remain retryable.
        if any(err!=-40520007 for _,err in src.failures):status='partial'
    elif module=='etf_flow':
        f=src.etfs()
        if len(f):
            for c in ('unit_total','nav','nav_adj','fund_splitratio'):
                if c not in f:f[c]=np.nan
            f=features.etf(store,d,f)
            if d>=src.today or f.nav.isna().any() or f.unit_total.isna().any():
                status='deferred'
                reason='ETF份额或净值待按源日期确认'
        elif len(old) and old.estimated_net_creation_cny.notna().all():
            store.mark(module,d,'complete');return 0
        elif len(old) and d==src.today:
            store.mark(module,d,'deferred','ETF口径在后续手动启动时按已结束的披露日确认');return 0
    elif module=='margin_financing':
        patch,edb=src.margin()
        if not len(patch) and not edb and len(old):
            has_total='margin_combined_cny' in old and old.loc[old.scope.eq('EDB_M0075992'),'margin_combined_cny'].notna().any()
            has_stocks='mrg_long_bal' in old and old.loc[old.scope.eq('ALL_A'),'mrg_long_bal'].notna().any()
            store.mark(module,d,'complete' if has_total and has_stocks else 'deferred','no new dated balance in this run')
            return 0
        if len(patch):
            store.put('stock_daily',d,patch,TWO,status=store.status('stock_daily',d).get('status','complete'))
        f=features.margins(store,d,store.frame('stock_daily',d),edb);keys=['date','scope']
        main=f[f.scope.eq('ALL_A')] if 'scope' in f else pd.DataFrame()
        has_edb=bool(edb) or (len(old) and 'margin_combined_cny' in old and old.loc[old.scope.eq('EDB_M0075992'),'margin_combined_cny'].notna().any())
        if not len(main) or pd.isna(main.iloc[0].get('mrg_long_bal')) or not has_edb:
            status='deferred'
            reason='逐股融资余额或市场两融总额尚未齐备'
    elif module=='options_surface':
        from enhanced_build import option_analytics
        f=src.options()
        if len(f):
            f=append(old,f,TWO)
            for c in [*OPT_FIELDS.split(','),'bid1','ask1','rv20_pct','spot_close']:
                if c not in f:f[c]=np.nan
            hist=store.history('options_surface',d,20,['date','underlying','spot_close'])
            h=pd.concat([hist,f[['date','underlying','spot_close']]],ignore_index=True).dropna().drop_duplicates(['date','underlying']).sort_values(['underlying','date'])
            h['rv']=h.groupby('underlying').spot_close.transform(lambda s:np.log(s/s.shift()).rolling(20).std()*np.sqrt(252)*100)
            f['rv20_pct']=f.underlying.map(h[h.date.eq(d)].set_index('underlying').rv)
            keys_by={'option_expiries':['date','underlying','expiry'],'option_strike_oi_gamma':['date','underlying','expiry','strike_price','call_put'],'gamma_scenario_by_strike':['date','underlying','expiry','strike_price']}
            def save(name,frame,sorting=None):
                if name in keys_by:store.put('analysis/'+name,d,frame,keys_by[name],replace_rows=True)
                return frame
            f=option_analytics(f,save);replace=True
            if f.close.isna().all() or len(src.option_scopes)<len(read_json(PACK/'process/option_underlyings.json',[])):status='partial'
        elif len(old) and not src.failures:
            store.mark(module,d,'complete');return 0
    elif module=='cross_asset':
        f=src.cross()
        if len(f):f=features.cross_features(store,d,f)
        if d>=src.today:status='deferred';reason='overnight source-market closes available next China session'
        elif src.failures:status='partial'
        elif f.empty and len(old):
            store.mark(module,d,'complete','only available source-market dates');return 0
        elif f.empty and d not in store.calendar() and not src.failures:status='no_observations';reason='no dated source-market quote'
    elif module=='policy_news':
        f=src.news();keys=['wind_news_id']
        if src.news_denied:status='unavailable';reason='Wind WND -40522015; no authority'
        elif not len(f) and not src.failures:status='no_observations';reason='no matching results in the requested security/news scope'
    else:raise ValueError(module)
    if not len(f) and status=='complete':status='partial';reason='Wind returned no validated observations'
    if src.failures:reason=(reason+' '+str(sorted(set(src.failures),key=str))).strip()
    n=store.put(module,d,f,keys,status=status,reason=reason,replace_rows=replace)
    if module=='etf_flow' and n:features.etf_groups(store,d)
    return n


def run(store,api,work,asof,*,window=None):
    errors=[]
    funding_changes={'etf_flow':set(),'margin_financing':set()}
    for day,modules in work.items():
        src=Source(api,store,day,asof)
        for module in modules:
            src.failures=[]
            try:
                count=run_module(module,src)
                entry=store.status(module,day)
                if window and entry.get('status')=='deferred' and not src.failures:
                    store.mark(module,day,'deferred',entry.get('reason',''),checked_window=window)
                if count and module in funding_changes:funding_changes[module].add(day)
                print(day,module,store.status(module,day).get('status'),count,flush=True)
            except (OSError,ValueError,RuntimeError,KeyError,TypeError,ArithmeticError) as exc:
                store.mark(module,day,'partial',str(exc))
                errors.append((day,module,str(exc)))
                print(day,module,'partial',str(exc),flush=True)
        try:
            if 'index_daily' in modules and store.path('index_daily',day):
                features.matured_labels(store,day)
            if {'index_daily','market_breadth'}&set(modules) and store.path('index_daily',day):
                features.style(store,day)
            if 'cross_asset' in modules and store.status('cross_asset',day).get('path'):
                features.aligned_cross(store,day)
        except (OSError,ValueError,RuntimeError,KeyError,TypeError,ArithmeticError) as exc:
            errors.append((day,'derived',str(exc)))
    # Late fund disclosures can change windows already published on later dates.
    for module,changed in funding_changes.items():
        if not changed:continue
        dates=store.dates(module);affected=set()
        for day in changed:affected.update([x for x in dates if x>day][:(60 if module=='etf_flow' else 20)])
        for day in sorted(affected-changed):
            try:
                f=store.frame(module,day)
                prior_state=store.status(module,day)
                metadata=dict(status=prior_state.get('status','complete'),reason=prior_state.get('reason',''),
                              checked_window=prior_state.get('checked_window_bjt'),replace_rows=True)
                if module=='etf_flow':
                    f['nav_source_confirmed']=f.get('nav_source_confirmed',pd.Series(day<asof,index=f.index)).fillna(day<asof)
                    f=features.etf(store,day,f)
                    store.put(module,day,f,TWO,**metadata)
                    features.etf_groups(store,day)
                else:
                    h=store.history(module,day,20,['date','scope','mrg_long_bal'])
                    z=pd.concat([h,f],ignore_index=True).sort_values(['scope','date'])
                    for n in (1,5,20):z[f'net_financing_{n}d_cny']=z.groupby('scope').mrg_long_bal.diff(n)
                    store.put(module,day,z[z.date.eq(day)],['date','scope'],**metadata)
            except (OSError,ValueError,RuntimeError,KeyError,TypeError,ArithmeticError) as exc:
                errors.append((day,module+' rolling',str(exc)))
    return errors


def validate(store,full=False):
    meta=store.meta
    if store.state_file.resolve()!=store.live.resolve()/'manifest.json':
        raise ValueError('Invalid incremental manifest path')
    for key in ('inventory','field_coverage'):
        item=meta[key]
        if digest(BASE/item['file'])!=item['sha256']:raise ValueError(item['file'])
    inventory=pq.ParquetFile(BASE/meta['inventory']['file']).read().to_pylist()
    if full:
        for row in inventory:
            path=BASE/row['path']
            if digest(path)!=row['sha256'] or pq.ParquetFile(path).metadata.num_rows!=row['rows']:raise ValueError(str(path))
    live=0
    for module,days in store.state['modules'].items():
        for day,row in days.items():
            if not row.get('path'):continue
            signature=row['sha256']
            expected=f'{module}/trade_date={day}/part-{signature[:20]}.parquet'
            path=store.live/expected
            if (module not in meta['modules'] or date.fromisoformat(day).isoformat()!=day or
                    row['path']!=expected or path.resolve()!=store.live.resolve()/expected):
                raise ValueError(f'Invalid incremental partition path: {module} {day}')
            table=pq.ParquetFile(path,page_checksum_verification=True).read()
            keys=table.select(row['keys']).to_pandas()
            observed={c:len(table)-table[c].null_count for c in table.column_names}
            if (digest(path)!=signature or len(table)!=row['rows'] or keys.isna().any().any()
                    or keys.duplicated().any() or row.get('observed',observed)!=observed):
                raise ValueError(str(path))
            live+=1
    print('Verified',len(inventory),'baseline inventory records;',live,'active incremental partitions',flush=True)


def collect_or_plan(store,args,parser):
    stamp=datetime.now(TZ);today=stamp.date()
    end=today if stamp.hour>=15 else today-timedelta(days=1)
    through=min(end,args.through or end,args.date or end).isoformat()
    single=args.date.isoformat() if args.date else None
    chosen=args.modules.split(',') if args.modules else None
    if chosen and not set(chosen)<=set(MODS):parser.error('Unknown module: '+str(set(chosen)-set(MODS)))
    if single and single>through:parser.error('The requested market day has not closed.')
    calendar=store.calendar();api=None
    known_end=store.state.get('calendar_checked_through',max(calendar))
    if through>known_end:
        api=Wind()
        start=(date.fromisoformat(known_end)+timedelta(days=1)).isoformat()
        extra=read_days(api,start,through)
        calendar=sorted(set(calendar)|set(extra))
        if args.command=='go':
            with publication_lock(store.live/'_local'):
                store.reload();store.state['calendar']=sorted(set(store.state['calendar'])|set(extra))
                store.state['calendar_checked_through']=through;store.save()
    window=disclosure_window(stamp)
    work=plan(store,calendar,through,chosen,single,window=window,retry_pending=args.retry_pending)
    # Foreign markets may trade on Chinese holidays; inspect their own source dates too.
    if through>store.cutoff and (not chosen or 'cross_asset' in chosen):
        start=max(date.fromisoformat(store.cutoff)+timedelta(days=1),args.date or date.min)
        for dt in pd.date_range(start,through):
            d=dt.date().isoformat()
            entry=store.status('cross_asset',d)
            checked=(entry.get('status')=='deferred' and entry.get('checked_window_bjt')==window)
            if (d not in calendar and entry.get('status') not in ('complete','no_observations')
                    and (not checked or args.retry_pending)):
                work.setdefault(d,{})['cross_asset']='source-market calendars'
        work=dict(sorted(work.items()))
    print(json.dumps(work,ensure_ascii=False,indent=2))
    if not work:
        print(f'截至 {through}，当前清单已覆盖本轮可更新项，行情取数 0 项。',flush=True)
    if args.command=='plan' or not work:return 0
    api=api or Wind()
    errors=run(store,api,work,today.isoformat(),window=window)
    return 2 if errors else 0


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=['go','plan','validate','publish'])
    parser.add_argument('--through',type=date.fromisoformat)
    parser.add_argument('--date',type=date.fromisoformat,help='Scope planning/repair to one source date.')
    parser.add_argument('--modules',help='Comma-separated module names.')
    parser.add_argument('--retry-pending',action='store_true',
                        help='Recheck previously probed disclosures or changed Wind entitlements.')
    parser.add_argument('--full',action='store_true',help='Verify every historical partition checksum.')
    args=parser.parse_args()
    if args.command=='validate':
        store = Store()
        validate(store, args.full)
        validate_screen(store.live.parent, store.state)
        return 0
    if args.command=='plan':
        return collect_or_plan(Store(),args,parser)
    try:
        with publication_lock(ROOT/'data'/'_local'/'run'):
            sync_main(ROOT,validate)
            store=Store()
            result=collect_or_plan(store,args,parser) if args.command=='go' else 0
            publish(ROOT,store,validate)
            return result
    except GitError as exc:
        print(f'远端发布未确认：{exc}',file=sys.stderr,flush=True)
        return 1


if __name__=='__main__':sys.exit(main())
