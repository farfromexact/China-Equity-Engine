"""Read-only, dated evidence for Radar. Inputs come from one verified publication tree."""
from collections import Counter, defaultdict
from datetime import date
from math import fsum, isfinite

import pandas as pd

from equity_features import stock_groups


EXTRA_MODULES = {'futures_daily', 'options_surface', 'analysis/option_expiries', 'cross_asset'}
STOCK_COLUMNS = ('wind_code', 'mkt_cap_ard', 'in_csi300', 'in_csi1000', 'close', 'pre_close',
                 'pct_chg')
COMPLETE = ('complete', 'baseline')


def number(value):
    return value if type(value) in (int, float) and isfinite(value) else None


def difference(current, previous):
    if number(current) is not None and number(previous) is not None:
        return current - previous


def by_key(rows, key='wind_code'):
    result = {}
    for row in rows:
        value = row.get(key)
        if value is None or value == '' or value in result:
            raise ValueError(f'Radar research: missing or duplicate {key} {value}')
        result[value] = row
    return result


def group_evidence(stocks, breadth):
    frame = pd.DataFrame(stocks, columns=STOCK_COLUMNS).set_index('wind_code')
    groups = stock_groups(frame)
    observed = by_key(breadth, 'scope')
    pairs = []
    for cap, code, flag in [('CAP_TOP300', '000300.SH', 'in_csi300'),
                            ('CAP_BOTTOM1000', '000852.SH', 'in_csi1000')]:
        def describe(scope):
            group = groups.get(scope)
            count = len(group) if group is not None else None
            row = observed.get(scope, {})
            matched = count is not None and count == row.get('member_count')
            return dict(scope=scope, members=count, breadth_members_match=matched,
                        valid_returns=row.get('return_count') if matched else None,
                        up_pct=number(row.get('up_pct')) if matched else None,
                        median_return_pct=number(row.get('median_return_pct')) if matched else None)

        size, index = describe(cap), describe(code)
        overlap = None
        if size['members'] and index['members'] and frame[flag].notna().all():
            overlap = len(groups[cap].index.intersection(groups[code].index))
        pairs.append(dict(cap_group=size, index_members=index, membership_flags=int(frame[flag].count()),
                          common_members=overlap,
                          common_pct_of_cap=100 * overlap / size['members'] if overlap is not None else None,
                          common_pct_of_index=100 * overlap / index['members'] if overlap is not None else None))
    return dict(basis='全体正总市值排序分组与当日 Wind 成分分开统计，重合按证券代码。广度来自 market_breadth。',
                stocks=len(frame), positive_cap=int(frame.mkt_cap_ard.gt(0).sum()), pairs=pairs)


def price_checks(stocks, previous):
    old = by_key(previous)
    checked = compared = 0
    conflicts, changed = [], []
    for row in stocks:
        code = row['wind_code']
        pre = number(row.get('pre_close'))
        if pre is None or pre <= 0:
            continue
        close, pct = number(row.get('close')), number(row.get('pct_chg'))
        if close is not None and pct is not None:
            checked += 1
            if abs((close / pre - 1) * 100 - pct) > .01:
                conflicts.append(code)
        prior = number(old.get(code, {}).get('close'))
        if prior is not None:
            compared += 1
            if abs(pre - prior) > .005:
                changed.append(code)
    return dict(basis='收盘与前收复算涨跌幅偏差超过 0.01 个百分点，或前收与上一交易日收盘差逾半分时列出。除权等原因待核，原件不变。',
                return_checked=checked, return_review=sorted(conflicts),
                prior_close_compared=compared, prior_close_review=sorted(changed))


def etf_evidence(rows, status):
    groups = defaultdict(list)
    for row in by_key(rows).values():
        if row.get('index_code'):
            groups[row['index_code']].append(row)

    def contributions(group):
        valid = [(r, number(r.get('estimated_net_creation_cny'))) for r in group
                 if r.get('nav_source_confirmed') is True and (number(r.get('nav')) or 0) > 0
                 and (number(r.get('unit_total')) or 0) > 0]
        valid = sorted(((r, x) for r, x in valid if x is not None),
                       key=lambda pair: (-abs(pair[1]), pair[0]['wind_code']))
        out = dict(products=len(group), usable=len(valid), net_cny=None, largest=None,
                   others_net_cny=None, largest_share_of_abs_pct=None)
        if status in COMPLETE and valid and len(valid) == len(group):
            top, amount = valid[0]
            gross = fsum(abs(value) for _, value in valid)
            out.update(net_cny=fsum(value for _, value in valid),
                       largest=dict(wind_code=top['wind_code'], name=top.get('name'), net_cny=amount),
                       others_net_cny=fsum(value for _, value in valid[1:]) if len(valid) > 1 else None,
                       largest_share_of_abs_pct=100 * abs(amount) / gross if gross else None)
        return out

    return dict(basis='已确认份额变化乘净值，限跟踪样本。最大贡献按绝对额排序，集中度分母为各产品绝对额之和。',
                sample=contributions(rows), unclassified=len(rows)-sum(map(len, groups.values())),
                by_index={code: contributions(groups[code]) for code in sorted(groups)})


def margin_evidence(rows, block):
    data = by_key(rows, 'scope')
    coverage = block['coverage']
    matched = coverage.get('by_exchange', {})
    full = coverage.get('margin_coverage_ok')
    total = data.get('ALL_A', {})
    edb = data.get('EDB_M0075992', {})
    return dict(basis='逐股融资余额、同样本变动、EDB 市场两融余额分别判断。分交易所分母见 drilldown.margin_financing。',
                latest_complete_date=block.get('latest_complete_date'), coverage_ok=full,
                unmatched={code: difference(row['expected'], row['matched']) for code, row in matched.items()},
                financing_balance_cny=number(total.get('mrg_long_bal')) if full else None,
                financing_change_1d_cny=number(total.get('net_financing_1d_cny')) if full else None,
                comparable_sample=block.get('comparable_sample'),
                market_margin_cny=(number(edb.get('margin_combined_cny'))
                                   if block.get('edb_status') == 'available' else None))


def futures_evidence(current, previous, indices, complete, prior_complete):
    old, today = by_key(previous), by_key(current)
    products = {}
    for product in sorted({r.get('product') for r in current if r.get('product')}):
        def chain(values):
            return sorted((r for r in values if r.get('product') == product),
                          key=lambda r: (r.get('delivery_month') or 0, r['wind_code']))

        def total(rows, ok):
            months = {r.get('delivery_month') for r in rows}
            if (ok and len(rows) == len(months) == 4 and None not in months
                    and all(number(r.get('oi')) is not None and r['oi'] >= 0 for r in rows)):
                return sum(r['oi'] for r in rows)

        active, expired = chain(today.values()), chain(old.values())
        now, then = total(active, complete), total(expired, prior_complete)
        contracts = []
        for row in active:
            code = row['wind_code']
            prior = old.get(code, {})
            oi = number(row.get('oi'))
            close = number(row.get('close'))
            spot = indices.get(row.get('spot_code'), {}).get('close')
            contracts.append(dict(wind_code=code, month=row.get('delivery_month'), dte=row.get('dte_calendar'),
                                  oi=oi, oi_change=difference(oi, prior.get('oi')), close=close,
                                  spot_code=row.get('spot_code'), basis_points=difference(close, spot)))
        comparable = now is not None and then is not None
        products[product] = dict(contracts=contracts, total_oi=now, previous_total_oi=then,
                                 total_oi_change=difference(now, then),
                                 prior_front=expired[0]['wind_code'] if then is not None else None,
                                 front_changed=(active[0]['wind_code'] != expired[0]['wind_code']
                                                if comparable else None),
                                 new_codes=sorted(r['wind_code'] for r in active if r['wind_code'] not in old)
                                 if comparable else None,
                                 dropped_codes=sorted(r['wind_code'] for r in expired if r['wind_code'] not in today)
                                 if comparable else None)
    return dict(basis='按交割月升序。持仓单位手，逐月仅比同代码，合计比较两日各自完整四个月份。基差为期货收盘减当日对应指数收盘点数。持仓变化不能直接确定移仓或多空方向。',
                products=products)

def option_evidence(day, rows, previous, terms, timestamp):
    prior = by_key(previous)
    chains = defaultdict(list)
    for row in by_key(rows).values():
        if row.get('underlying') and row.get('expiry'):
            chains[row['underlying'], str(row['expiry'])].append(row)
    summary = {}
    for row in terms:
        key = row.get('underlying'), str(row.get('expiry'))
        if key in summary:
            raise ValueError(f'Duplicate option expiry {key}')
        summary[key] = row

    def book(row):
        stamp = timestamp(row.get('book_timestamp_bjt'))
        bid, ask = number(row.get('bid1')), number(row.get('ask1'))
        if (stamp and stamp.date().isoformat() == day and bid is not None and ask is not None
                and 0 < bid <= ask):
            return [bid, ask, stamp.isoformat()]

    def iv(row):
        value = number(row.get('iv_pct'))
        return value if value is not None and value > 0 else None

    tenors, fixed, seen = [], [], set()
    books = 0
    for key, chain in sorted(chains.items()):
        underlying, expiry = key
        meta = summary.get(key, {})
        count = len(chain)
        iv_count = sum(iv(r) is not None for r in chain)
        quotes = sum(book(r) is not None for r in chain)
        books += quotes
        matched = meta.get('directory_contracts') == count and meta.get('iv_count') == iv_count
        strike = number(meta.get('atm_strike')) if matched else None
        dte = (date.fromisoformat(expiry) - date.fromisoformat(day)).days
        tenors.append([underlying, expiry, dte, count, iv_count, quotes, matched, strike,
                       number(meta.get('atm_iv_pct')) if matched else None,
                       number(meta.get('rr25_call_minus_put_pp')) if matched else None])
        if underlying in seen or dte < 0:
            continue
        seen.add(underlying)
        if strike is None:
            continue
        counts = Counter(r['multiplier'] for r in chain if number(r.get('multiplier')) is not None)
        if not counts:
            continue
        lot = min(counts, key=lambda x: (-counts[x], x))
        for side in ('认购', '认沽'):
            candidates = [r for r in chain if r.get('call_put') == side and r.get('multiplier') == lot
                          and r.get('strike_price') == strike]
            if len(candidates) != 1:
                continue
            leg = candidates[0]
            code = leg['wind_code']
            old = prior.get(code)
            same = (all(leg.get(f) == old.get(f) for f in
                        ('underlying', 'expiry', 'strike_price', 'call_put', 'multiplier')) if old else None)
            old_iv = iv(old) if same else None
            fixed.append([underlying, expiry, strike, lot, side, code, number(leg.get('close')),
                          number(leg.get('volume')), iv(leg), same, old_iv, difference(iv(leg), old_iv),
                          book(leg)])
    return dict(basis='按到期日分列。固定核验取当日最近月 ATM，逐腿按代码、标的、到期、行权价、方向及乘数核前一交易日。IV 为年化百分数，盘口为买一、卖一、实际北京时间，缺盘口不代表可成交。',
                contracts=len(rows), iv_observed=sum(iv(r) is not None for r in rows),
                valid_books=books, expiries=len(tenors), near_legs_expected=len(seen)*2,
                tenor_columns=['underlying','expiry','dte','contracts','iv_count','valid_books',
                               'counts_match','atm_strike','atm_iv_pct','rr25_call_minus_put_pp'],
                tenors=tenors,
                fixed_columns=['underlying','expiry','strike','multiplier','side','wind_code','close',
                               'volume','iv_pct','same_contract','prior_iv_pct','change_pp','book'],
                fixed_contracts=fixed)


# Tenors describe the instrument, never the age of a price or a rolling window.
TENORS = {'G0000887': '2Y', 'G0000891': '10Y', 'S0059749': '10Y',
          **{f'{prefix}{days:03}.IB': f'{days}D' for prefix in ('R', 'DR') for days in (1, 7, 14)},
          **{f'204{days:03}.SH': f'{days}D' for days in (1, 7, 14)},
          '131810.SZ': '1D', '131801.SZ': '7D', '131802.SZ': '14D'}


def cross_evidence(cutoff, observations, calendar, timestamp, reference=None):
    history = defaultdict(list)
    for day, rows in observations:
        for code, row in by_key(rows).items():
            history[code].append((day, row))
    aligned, later, earlier = [], [], []
    for code, items in sorted(history.items()):
        for i, (day, row) in enumerate(items):
            alignment = row.get('asof_alignment')
            applied = None
            if alignment in ('next_A_session', 'same_A_session'):
                applied = next((d for d in calendar
                                if d > day or (d == day and alignment == 'same_A_session')), None)
            if applied != cutoff and i != len(items) - 1:
                continue
            stamp = timestamp(row.get('fetched_at_bjt'))
            close = number(row.get('close'))
            last = number(items[i-1][1].get('close')) if i else None
            record = [code, row.get('asset_type'), day, stamp.isoformat() if stamp else None,
                      alignment, applied, close, number(row.get('ret_1d_pct')), number(row.get('change_1d_bp')),
                      items[i-1][0] if i else None,
                      close == last if close is not None and last is not None else None]
            if reference is not None:
                meta = reference[0].get(code, {})
                record.extend([meta.get('name') or row.get('asset_name'), TENORS.get(code), meta.get('unit')])
            if applied == cutoff:
                aligned.append(record)
            elif applied is None or applied > cutoff:
                later.append(record)
            else:
                earlier.append(record)
    result = dict(basis='截止日及此前四个已有源分区。aligned 为归属当日的源观测，仍须核采集时间。later 是后续或归属未定的最新值，不得倒推当日。earlier 为缺当日时的旧值。同值仅作提示。下一交易日未登记时归属日期留空。',
                columns=['wind_code','asset_type','source_date','acquired_at_bjt','asof_alignment',
                         'a_trade_date','close','ret_1d_pct','change_1d_bp','previous_source_date','repeat_close'],
                aligned=aligned, later=later, earlier=earlier)
    if reference is not None:
        result['columns'].extend(['label', 'tenor', 'unit'])
        result['reference'] = reference[1]
        result['change_units'] = {'ret_1d_pct': 'percent_vs_previous_close', 'change_1d_bp': 'bp'}
    return result


def research_context(day, sessions, cross_days, load, timestamp, indices, breadth, drilldown, raw, reference=None):
    prior = max((d for d in sessions if d < day), default=None)
    sources = {}

    def read(module, d, columns=None):
        if not d:
            return []
        block, rows = load(module, d, columns)
        entry = {k: block[k] for k in ('status', 'source', 'source_date', 'acquired_at_bjt')}
        if block.get('latest_by_field_bjt'):
            entry['latest_by_field_bjt'] = block['latest_by_field_bjt']
        sources.setdefault(module, {})[d] = dict(entry, rows=len(rows))
        return rows

    stocks = read('stock_daily', day, STOCK_COLUMNS)
    old_stocks = read('stock_daily', prior, ('wind_code', 'close'))
    fields = ('wind_code', 'product', 'spot_code', 'delivery_month', 'dte_calendar', 'oi', 'close')
    daily = read('futures_daily', day, fields)
    previous = read('futures_daily', prior, fields)
    fields = ('wind_code', 'underlying', 'expiry', 'strike_price', 'call_put', 'multiplier', 'volume',
              'close', 'iv_pct', 'us_impliedvol', 'delta', 'bid1', 'ask1', 'book_timestamp_bjt')
    options = read('options_surface', day, fields)
    yesterday = read('options_surface', prior, fields)
    terms = read('analysis/option_expiries', day)
    cross = [(d, read('cross_asset', d)) for d in cross_days]
    status = sources['futures_daily']
    result = dict(schema_version=1, trade_date=day, previous_trade_date=prior, sources=sources,
                timing='来源按源日登记。acquired_at_bjt 取所用原件相关字段取得时间最大值，含后补。期限表沿用期权原件时间。数据归属日不能证明收盘时已知。',
                groups=group_evidence(stocks, breadth) if stocks else None,
                price_checks=price_checks(stocks, old_stocks) if stocks else None,
                etf=(etf_evidence(raw['etf_flow'], drilldown['etf_flow']['status']) if raw['etf_flow'] else None),
                margin=(margin_evidence(raw['margin_financing'], drilldown['margin_financing'])
                        if raw['margin_financing'] else None),
                futures=(futures_evidence(daily, previous, indices, status[day]['status'] in COMPLETE,
                                          status.get(prior, {}).get('status') in COMPLETE) if daily else None),
                options=option_evidence(day, options, yesterday, terms, timestamp) if options else None,
                cross_asset=cross_evidence(day, cross, sorted(sessions), timestamp, reference) if any(r for _, r in cross) else None)
    if reference is not None:
        result['units_version'] = 1
        if result['futures']:
            for product in result['futures']['products'].values():
                for row in product['contracts']:
                    spot = number(indices.get(row['spot_code'], {}).get('close'))
                    value = row['basis_points']
                    row['basis_pct'] = value / spot * 100 if value is not None and spot and spot > 0 else None
            result['futures']['basis_pct_unit'] = 'percent_of_spot'
        if result['etf']:
            etf = result['etf']
            etf['source_date'] = day
            etf['disclosure_status'] = drilldown['etf_flow']['status']
            etf['confirmed_rows'] = sum(r.get('nav_source_confirmed') is True for r in raw['etf_flow'])
            etf['flow_available'] = etf['sample']['net_cny'] is not None
            etf['units'] = {'unit_total': 'fund_units', 'nav': 'CNY_per_unit', 'net_cny': 'CNY'}
            etf['basis'] += '份额及净值需按源日确认。未确认或样本不全时，缺值不代表零申赎。'
            if etf['disclosure_status'] not in COMPLETE and prior:
                previous_etf = read('etf_flow', prior)
                previous_status = sources['etf_flow'][prior]['status']
                if previous_etf and previous_status in COMPLETE:
                    etf['previous_session'] = dict(source_date=prior, status=previous_status,
                        sample=etf_evidence(previous_etf, previous_status)['sample'])
    return result
