"""Manual A-share Wind collector. Run 'data.cmd go' from China-Equity-Engine."""
import argparse
from datetime import date, datetime, timedelta, timezone
import json
import sys

import numpy as np
import pandas as pd

from equity_store import PACK, ROOT, Store, publication_lock, read_json
from equity_collect import Source, ETF_QUOTE_FIELDS, FUT_FIELDS, INDICES, INDEX_FIELDS, OPT_FIELDS
from equity_wind import Wind
import equity_features as features
from equity_publish import GitError, publish, sync_main
from equity_screen import validate_screen
from equity_timing import RunTiming
from equity_validate import PublicationValidation, validate
from equity_minutes import FUTURES_MINUTES, needs_position_repair, repair_positions
from equity_settlement import LOCAL_CHECK, RECHECK, audit_settlements, reconcile
from equity_margin import LOCAL_MARGIN, audit_margin, current_check
from equity_option_repair import OPTION_REPAIR_COLUMNS, option_gaps
from equity_stock_repair import stock_gaps, sector_gaps, repair_quotes

TZ=timezone(timedelta(hours=8))
MODS=('index_daily','stock_daily','market_breadth','sector_rotation','futures_daily','futures_basis_spread',
      'futures_intraday_30m','futures_intraday_5m','analysis/index_intraday_30m','analysis/index_intraday_5m',
      'cffex_member_positions','etf_flow','margin_financing','options_surface','cross_asset','policy_news')
LATE={'cffex_member_positions','etf_flow','margin_financing','cross_asset','policy_news'}
TWO=['date','wind_code']
LOOKBACK = 20
LOCAL_POSITIONS = '本地合并期指分钟持仓别名'
FIELD_AUDITS = {
    'stock_daily': (stock_gaps, ['wind_code', 'pct_chg', 'amt', 'mkt_cap_ard', 'maxupordown']),
    'sector_rotation': (sector_gaps, ['wind_code', 'observed_members', 'close', 'pct_chg', 'amt', 'turn']),
    'options_surface': (option_gaps, list(OPTION_REPAIR_COLUMNS)),
}


def read_days(api,start,end):
    if start>end:return []
    raw=api.call('tdays',start,end,'')
    if raw['error'] or not raw['data']:raise RuntimeError(f'Wind trading calendar unavailable: {raw["error"]}')
    return sorted({str(v)[:10] for v in raw['data'][0] if start<=str(v)[:10]<=end})


def disclosure_window(stamp):
    phase='after_close' if stamp.hour>=15 else 'before_close'
    return f'{stamp.date().isoformat()}/{phase}'


def gap_reason(gaps):
    return '待补字段 ' + '、'.join(f'{field}({len(codes)})' for field, codes in gaps.items())


def audit_day(store, day, selected, add, today):
    """Inspect effective cells, including immutable baseline dates and legacy complete entries."""
    for module, (inspect, columns) in FIELD_AUDITS.items():
        if module not in selected or not store.path(module, day):
            continue
        frame = store.frame(module, day, columns)
        if module == 'options_surface':
            confirmed = store.status(module, day).get('untraded_close_checked_bjt')
            gaps = inspect(frame, confirm_closes=day < today and not confirmed)
        else:
            gaps = inspect(frame)
        if gaps:
            add(day, module, gap_reason(gaps))
    for module in FUTURES_MINUTES:
        if module not in selected or not store.path(module, day):
            continue
        entry = store.status(module, day)
        if entry.get('observed', {}).get('position') == entry.get('rows', -1):
            continue
        positions = store.frame(module, day, ['position']).position
        if positions.isna().any():
            add(day, module, '期指分钟持仓缺失')
        elif needs_position_repair(module, entry) and entry.get('status') == 'complete':
            add(day, module, LOCAL_POSITIONS)


def plan(store,days,through,only=None,one_day=None,*,window=None,retry_pending=False):
    selected=set(only or MODS)
    work={}
    recent = [one_day] if one_day else sorted({day for day in days if day <= through})[-LOOKBACK:]
    def add(day,module,why):
        if module in selected and day<=through and (not one_day or one_day==day):
            state=store.status(module,day)
            if why in (RECHECK, LOCAL_CHECK):
                # The settlement audit has its own two-partition retry check.
                # Keep any normal daily task too, e.g. an unrelated missing OI.
                work.setdefault(day, {}).setdefault(module, why)
                return
            if state.get('reason') == RECHECK and why == 'deferred':
                return
            if day not in recent and (module == 'margin_financing' or state.get('reason','').startswith('待补字段 ')):
                return
            if window and not retry_pending:
                if state.get('status')=='unavailable':
                    return
                if state.get('status') in ('deferred','partial') and state.get('checked_window_bjt')==window:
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
    for day in recent:
        if day <= through:
            audit_day(store, day, selected, add, window[:10] if window else through)
            if 'margin_financing' in selected:
                why = audit_margin(store, day, window, retry_pending)
                if why == LOCAL_MARGIN:
                    work.setdefault(day, {})['margin_financing'] = why
                elif why:
                    add(day, 'margin_financing', why)
    if 'futures_daily' in selected:
        sessions = sorted(d for d in set(days) if d <= through or one_day)
        audit_settlements(store, sessions, recent, add, window, retry_pending, one_day)
    return {day:{m:row[m] for m in MODS if m in row} for day,row in sorted(work.items())}


def append(old,new,keys):
    if not len(old):return new
    if not len(new):return old
    if old.duplicated(keys).any() or new.duplicated(keys).any():raise ValueError('Duplicate source key')
    return new.set_index(keys).combine_first(old.set_index(keys)).reset_index()


def run_module(module,src,timing=None,*,refresh_margin=False):
    timing = timing or RunTiming()
    store,d=src.store,src.d
    old=store.frame(module,d) if module != 'margin_financing' else None
    previous = store.status(module, d)
    keys=TWO
    reason=''
    status='complete'
    replace=False
    if module=='index_daily':
        f=src.indices()
        f=append(old,f,TWO)
        if len(f):
            with timing.stage('derived', day=d, module=module):
                f=features.idx_daily(store,d,f)
        required = [field for field in INDEX_FIELDS.split(',') if field != 'turn']
        if len(f)!=len(INDICES) or f.reindex(columns=required).isna().any().any():
            status='partial';reason='指数代码或日线字段覆盖不足'
    elif module=='stock_daily':
        # Missing delayed fields do not invalidate the daily security directory.
        full_universe = len(old) and (previous.get('status') == 'complete'
                                     or ('universe_expected' in old and len(old) == old.universe_expected.max()))
        f = repair_quotes(src, module, old)
        if not full_universe:
            f = append(f, src.stock(), TWO)
        current = append(old,f,TWO)
        if len(current) and 'universe_expected' in current and len(current)<current.universe_expected.max():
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
        current = append(old, f, TWO)
        gaps = stock_gaps(current)
        if gaps and status == 'complete':
            status, reason = 'deferred', gap_reason(gaps)
        if f.empty and len(old):
            if src.failures:
                reason = (reason+' '+str(sorted(set(src.failures),key=str))).strip()
            store.mark(module, d, status, reason)
            return 0
    elif module=='market_breadth':
        with timing.stage('derived', day=d, module=module):
            stocks=store.frame('stock_daily',d);f=features.breadth(store,d,stocks) if len(stocks) else pd.DataFrame();keys=['date','scope']
        stock_status = store.status('stock_daily',d)
        if stock_status.get('status') in ('partial', 'deferred'):
            status, reason = stock_status['status'], stock_status.get('reason', '')
        replace = True
    elif module=='sector_rotation':
        keys=['date','level','wind_code']
        if old.empty:
            f = src.sectors()
        else:
            patch = repair_quotes(src, module, old)
            f = append(old, patch, keys)
        if len(f):
            if old.empty or {'pct_chg','amt'} & set(patch):
                with timing.stage('derived', day=d, module=module):
                    f=features.sector(store,d,f,store.frame('stock_daily',d))
            gaps = sector_gaps(f)
            if gaps:
                status, reason = 'deferred', gap_reason(gaps)
            if not old.empty and patch.empty:
                if src.failures:
                    reason = (reason+' '+str(sorted(set(src.failures),key=str))).strip()
                store.mark(module, d, status, reason)
                return 0
            replace = True
    elif module=='futures_daily':
        f=src.futures()
        f=append(old,f,TWO)
        if len(f):
            with timing.stage('derived', day=d, module=module):
                f=features.futures(store,d,f)
        if (len(f)!=len(src.contracts()) or len(f)<16 or f.reindex(columns=FUT_FIELDS.split(',')).isna().any().any()
                or f.settle.le(0).any()):
            status='partial';reason='真实合约或期指日线字段覆盖不足'
    elif module=='futures_basis_spread':
        with timing.stage('derived', day=d, module=module):
            fut=store.frame('futures_daily',d);f=features.basis(store,d,fut) if len(fut) else pd.DataFrame()
        if len(f) and (f.spot_close.isna().any() or store.status('futures_daily',d).get('status')=='partial'):status='partial'
    elif 'intraday' in module:
        if needs_position_repair(module, previous):
            repaired = repair_positions(store, module, d)
            if previous['status'] == 'complete' and old.position.notna().all():
                return repaired
        cash=module.startswith('analysis/');size=30 if module.endswith('30m') else 5
        keys=['timestamp_bjt','wind_code'];f=src.minutes(size,cash)
        current=append(old,f,keys)
        expected=(len(INDICES) if cash else len(src.contracts()))*(240//size)
        if len(current)<expected:status='partial';reason=f'{len(current)} of {expected} source bars'
        if not cash and len(current) and current.reindex(columns=['position']).position.isna().any():
            status, reason = 'partial', '期指分钟持仓缺失'
        if not len(f) and expected and len(current)==expected:
            store.mark(module,d,status,reason)
            return 0
    elif module=='cffex_member_positions':
        keys=['date','wind_code','board','ranks'];f=src.members()
        if len(f):
            with timing.stage('derived', day=d, module=module):
                f=features.member_features(store,d,append(old,f,keys));replace=True
        # Some non-reportable contracts have no board. Failed API calls remain retryable.
        if any(err!=-40520007 for _,err in src.failures):status='partial'
    elif module=='etf_flow':
        f=src.etfs()
        if len(f):
            with timing.stage('derived', day=d, module=module):
                for c in ('unit_total','nav','nav_adj','fund_splitratio'):
                    if c not in f:f[c]=np.nan
                f=features.etf(store,d,f)
            if (d>=src.today or len(f)<getattr(src,'etf_expected_quotes',len(f))
                    or not f.nav_source_confirmed.all() or f.nav.isna().any() or f.unit_total.isna().any()):
                status='deferred'
                reason='ETF份额或净值待按源日期确认'
            elif f.reindex(columns=ETF_QUOTE_FIELDS).isna().any().any():
                status='partial'
                reason='ETF日线行情覆盖不足'
        elif len(old) and not getattr(src,'etf_expected_quotes',0) and old.estimated_net_creation_cny.notna().all():
            store.mark(module,d,'complete');return 0
        elif len(old) and d==src.today:
            store.mark(module,d,'deferred','ETF口径在后续手动启动时按已结束的披露日确认');return 0
    elif module=='margin_financing':
        patch,edb=src.margin()
        if patch.empty and not edb and not refresh_margin and current_check(store, d) and not src.failures:
            return 0
        if len(patch):
            stock_entry = store.status('stock_daily',d)
            store.put('stock_daily',d,patch,TWO,status=stock_entry.get('status','complete'),
                      reason=stock_entry.get('reason',''),checked_window=stock_entry.get('checked_window_bjt'))
        with timing.stage('derived', day=d, module=module):
            return features.rebuild_margins(store, d, edb, failures=src.failures)
    elif module=='options_surface':
        from enhanced_build import option_analytics
        f=src.options()
        current = append(old, f, TWO)
        gaps = option_gaps(current)
        if gaps:
            status, reason = 'deferred', gap_reason(gaps)
        if len(current) and ('close' not in current or current.close.isna().all() or
                set(read_json(PACK/'process/option_underlyings.json',[])) - src.option_scopes):
            status = 'partial'
            reason = reason or '期权目录或收盘价覆盖不足'
        if len(f):
            with timing.stage('derived', day=d, module=module):
                f=current
                for c in [*OPT_FIELDS.split(','),'bid1','ask1','rv20_pct','spot_close']:
                    if c not in f:f[c]=np.nan
                hist=store.history('options_surface',d,20,['date','underlying','spot_close'])
                h=pd.concat([hist,f[['date','underlying','spot_close']]],ignore_index=True).dropna().drop_duplicates(['date','underlying']).sort_values(['underlying','date'])
                h['rv']=h.groupby('underlying').spot_close.transform(lambda s:np.log(s/s.shift()).rolling(20).std()*np.sqrt(252)*100)
                f['rv20_pct']=f.underlying.map(h[h.date.eq(d)].set_index('underlying').rv)
                keys_by={'option_expiries':['date','underlying','expiry'],'option_strike_oi_gamma':['date','underlying','expiry','strike_price','call_put'],'gamma_scenario_by_strike':['date','underlying','expiry','strike_price']}
                def save(name,frame,sorting=None):
                    if name in keys_by:
                        store.put('analysis/'+name,d,frame,keys_by[name],status=status,
                                  reason=reason,replace_rows=True)
                    return frame
                f=option_analytics(f,save);replace=True
        elif len(old):
            if src.failures:
                reason = (reason+' '+str(sorted(set(src.failures),key=str))).strip()
            store.mark(module, d, status, reason)
            for name in ('option_expiries','option_strike_oi_gamma','gamma_scenario_by_strike'):
                if store.status('analysis/'+name, d).get('path'):
                    store.mark('analysis/'+name,d,status,reason)
            return 0
    elif module=='cross_asset':
        f=src.cross()
        if len(f):
            with timing.stage('derived', day=d, module=module):
                f=features.cross_features(store,d,f)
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
    if module=='etf_flow' and n:
        with timing.stage('derived', day=d, module='analysis/etf_index_flows'):
            features.etf_groups(store,d)
    return n


def run(store,api,work,asof,*,window=None,timing=None,through=None,one_day=None,retry_pending=False):
    timing = timing or RunTiming()
    with store.batch():
        daily = {d: store.path('futures_daily', d) for d, tasks in work.items() if 'futures_daily' in tasks}
        errors = collect_modules(store, api, work, asof, window, timing)
        if daily:
            sessions = [d for d in store.calendar() if one_day or d <= (through or asof)]
            targets = set(daily)
            if not one_day:
                changed = {d for d, path in daily.items() if store.path('futures_daily', d) != path}
                targets.update(prev for prev, day in zip(sessions, sessions[1:]) if day in changed)
            reconcile(store, api, sessions, targets, asof, window, retry_pending, timing)
        return errors


def collect_modules(store, api, work, asof, window, timing):
    timing = timing or RunTiming()
    errors=[]
    etf_changes = set()
    margin_refresh = set()
    # Interleave source repairs with forward recalculation in date order. A day
    # hit by several overlapping windows is rebuilt exactly once.
    margin_dates = store.dates('margin_financing')
    candidates = set(work)
    for start, tasks in work.items():
        if {'margin_financing', 'stock_daily', 'index_daily'} & tasks.keys():
            candidates.update([d for d in margin_dates if d > start][:20])
    cap_changes = set()
    rank_changes = set()
    for day in sorted(candidates):
        modules = dict(work.get(day, {}))
        if modules.get('futures_daily') in (RECHECK, LOCAL_CHECK):
            del modules['futures_daily']
        if day in margin_refresh:
            modules.setdefault('margin_financing', LOCAL_MARGIN)
        if not modules:
            continue
        # A targeted source correction also refreshes its local projections.
        if 'stock_daily' in modules and store.path('market_breadth', day):
            modules.setdefault('market_breadth', '重算市场广度')
        if 'futures_daily' in modules and store.path('futures_basis_spread', day):
            modules.setdefault('futures_basis_spread', '重算期指基差')
        src=Source(api,store,day,asof)
        for module in MODS:
            if module not in modules:
                continue
            src.failures=[]
            previous = store.status(module, day)
            before = previous.get('observed', {})
            with timing.stage('module', day=day, module=module) as event:
                try:
                    local_margin = module == 'margin_financing' and modules[module] == LOCAL_MARGIN
                    if module == 'margin_financing':
                        previous_check = current_check(store, day)
                        source_before = store.path('stock_daily', day)
                    if local_margin:
                        count = features.rebuild_margins(store, day, checked_window=previous.get('checked_window_bjt'))
                    else:
                        count=run_module(module,src,timing,refresh_margin=day in margin_refresh)
                    entry=store.status(module,day)
                    # An optional WST book failure does not invalidate the dated WSS check.
                    failed = any(method != 'wst' for method, _ in src.failures)
                    if module == 'options_surface':
                        checked = previous.get('untraded_close_checked_bjt')
                        if getattr(src, 'confirm_closes', False) and not failed:
                            checked = asof
                        if checked:
                            entry['untraded_close_checked_bjt'] = checked
                    if window and entry.get('status') in ('deferred', 'partial') and not failed and not local_margin:
                        store.mark(module,day,entry['status'],entry.get('reason',''),checked_window=window)
                    if count and previous.get('sha256') != entry.get('sha256'):
                        if module == 'etf_flow':
                            etf_changes.add(day)
                        if module in ('stock_daily', 'index_daily') and store.path('margin_financing', day):
                            modules.setdefault('margin_financing', LOCAL_MARGIN)
                            margin_refresh.add(day)
                            if module == 'index_daily':
                                margin_refresh.update([d for d in margin_dates if d > day][:19])
                        if module == 'margin_financing' and (not previous_check or
                                                            store.path('stock_daily', day) != source_before):
                            margin_refresh.update([d for d in margin_dates if d > day][:20])
                    if count and (previous.get('path') or day <= store.cutoff):
                        observed = entry['observed']
                        if module == 'stock_daily' and observed.get('mkt_cap_ard', 0) > before.get('mkt_cap_ard',0):
                            cap_changes.add(day)
                        if module == 'sector_rotation' and observed.get('pct_chg', 0) > before.get('pct_chg',0):
                            rank_changes.add(day)
                    event.update(status=store.status(module,day).get('status'), rows=count)
                    print(day,module,event['status'],count,flush=True)
                except (OSError,ValueError,RuntimeError,KeyError,TypeError,ArithmeticError) as exc:
                    if module in FIELD_AUDITS or module in ('market_breadth', 'futures_basis_spread', 'margin_financing'):
                        raise
                    store.mark(module,day,'partial',str(exc))
                    errors.append((day,module,str(exc)))
                    event.update(status='partial', rows=0)
                    print(day,module,'partial',str(exc),flush=True)
        try:
            if 'index_daily' in modules and store.path('index_daily',day):
                with timing.stage('derived', day=day, module='analysis/index_forward_labels'):
                    features.matured_labels(store,day)
            if {'index_daily','market_breadth'}&set(modules) and store.path('index_daily',day):
                with timing.stage('derived', day=day, module='analysis/style_relative_performance'):
                    features.style(store,day)
            if 'cross_asset' in modules and store.status('cross_asset',day).get('path'):
                with timing.stage('derived', day=day, module='analysis/cross_asset_aligned'):
                    features.aligned_cross(store,day)
        except (OSError,ValueError,RuntimeError,KeyError,TypeError,ArithmeticError) as exc:
            raise RuntimeError(f'{day} 派生指标重算失败') from exc

    for module, changed, horizon, calculate in (
        ('sector_rotation', rank_changes, 4, features.sector_rolling),
        ('market_breadth', cap_changes, 19, features.breadth_rolling),
    ):
        if not changed:
            continue
        dates = store.dates(module)
        affected = {d for start in changed for d in [t for t in dates if t > start][:horizon]}
        for day in sorted(affected - changed):
            with timing.stage('derived', day=day, module=module, operation='rolling'):
                entry = store.status(module, day)
                frame = calculate(store, day, store.frame(module, day))
                keys = ['date','level','wind_code'] if module == 'sector_rotation' else ['date','scope']
                store.put(module, day, frame, keys, replace_rows=True,
                          status=entry.get('status','complete'), reason=entry.get('reason',''),
                          checked_window=entry.get('checked_window_bjt'))
    if etf_changes:
        dates = store.dates('etf_flow')
        affected = {d for start in etf_changes for d in [t for t in dates if t > start][:60]}
        for day in sorted(affected - etf_changes):
            with timing.stage('derived', day=day, module='etf_flow', operation='rolling'):
                prior = store.status('etf_flow', day)
                f = store.frame('etf_flow', day)
                f['nav_source_confirmed'] = f.get('nav_source_confirmed',pd.Series(day<asof,index=f.index)).fillna(day<asof)
                f = features.etf(store,day,f)
                store.put('etf_flow',day,f,TWO,status=prior.get('status','complete'),reason=prior.get('reason',''),
                          checked_window=prior.get('checked_window_bjt'),replace_rows=True)
                features.etf_groups(store,day)
    return errors


def collect_or_plan(store,args,parser,timing):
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
        with timing.stage('wind_connect'):
            api=Wind(timing)
        start=(date.fromisoformat(known_end)+timedelta(days=1)).isoformat()
        with timing.stage('wind_calendar', day=through):
            extra=read_days(api,start,through)
        calendar=sorted(set(calendar)|set(extra))
        if args.command=='go':
            with publication_lock(store.live/'_local'):
                store.reload();store.state['calendar']=sorted(set(store.state['calendar'])|set(extra))
                store.state['calendar_checked_through']=through;store.save()
    with timing.stage('plan', through=through):
        window=disclosure_window(stamp)
        work=plan(store,calendar,through,chosen,single,window=window,retry_pending=args.retry_pending)
        # Foreign markets may trade on Chinese holidays; inspect their own source dates too.
        if through>store.cutoff and (not chosen or 'cross_asset' in chosen):
            start=max(date.fromisoformat(store.cutoff)+timedelta(days=1),args.date or date.min)
            for dt in pd.date_range(start,through):
                d=dt.date().isoformat()
                entry=store.status('cross_asset',d)
                checked=(entry.get('status') in ('partial','deferred') and entry.get('checked_window_bjt')==window)
                if (d not in calendar and entry.get('status') not in ('complete','no_observations')
                        and (not checked or args.retry_pending)):
                    work.setdefault(d,{})['cross_asset']='source-market calendars'
            work=dict(sorted(work.items()))
    print(json.dumps(work,ensure_ascii=False,indent=2))
    if not work:
        print(f'截至 {through}，当前清单已覆盖本轮可更新项，行情取数 0 项。',flush=True)
    if args.command=='plan' or not work:return 0
    needs_wind = any(module not in ('market_breadth', 'futures_basis_spread')
                     and why not in (LOCAL_POSITIONS, LOCAL_MARGIN, LOCAL_CHECK)
                     for modules in work.values() for module, why in modules.items())
    if api is None and needs_wind:
        with timing.stage('wind_connect'):
            api=Wind(timing)
    with timing.stage('collection'):
        errors=run(store,api,work,today.isoformat(),window=window,timing=timing,
                   through=through,one_day=single,retry_pending=args.retry_pending)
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
    timing = RunTiming()
    if args.command=='plan':
        return collect_or_plan(Store(),args,parser,timing)
    live = ROOT/'data'
    result = 1
    try:
        if args.command=='validate':
            store=Store()
            with timing.stage('audit', full=args.full):
                validate(store, args.full)
                validate_screen(store.live.parent, store.state)
            result=0
            return result
        with publication_lock(live/'_local'/'run'):
            validation = PublicationValidation(live, timing)
            with timing.stage('sync'):
                sync_main(ROOT,validation)
            store=Store()
            collected=collect_or_plan(store,args,parser,timing) if args.command=='go' else 0
            with timing.stage('publication'):
                publish(ROOT,store,validation)
            result=collected
            return result
    except GitError as exc:
        print(f'远端发布未确认：{exc}',file=sys.stderr,flush=True)
        return 1
    finally:
        timing.report(args.command, live/'_local'/'timings.jsonl', result)


if __name__=='__main__':sys.exit(main())
