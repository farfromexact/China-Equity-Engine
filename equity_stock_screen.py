"""Produce the full A-share cross-section and a compact, reproducible text screen."""
from bisect import bisect_left
from hashlib import sha256
import json
import math

import numpy as np
import pandas as pd


STOCK_PATH = 'data/chat/radar_stock_candidates.json'
ROW_PATHS = tuple(f'data/chat/stock_rows/{i:02d}.csv' for i in range(1, 9))
STOCK_OUTPUTS = (STOCK_PATH, *ROW_PATHS)
HISTORY_FIELDS = ('wind_code', 'trade_status', 'pct_chg', 'amt')
QUOTE_TIMES = ('fetched_at_bjt', 'wss_quote_fetched_at_bjt', 'mkt_cap_ard_fetched_at_bjt',
               'maxupordown_fetched_at_bjt')
STOCK_FIELDS = (*HISTORY_FIELDS, 'close', 'mkt_cap_ard', 'sw_l1', 'universe_expected', *QUOTE_TIMES)
MIN_TURNOVER = 100_000_000
MIN_EXCESS = 5


def file_ref(path, raw):
    return {'path': path, 'bytes': len(raw), 'sha256': sha256(raw).hexdigest()}


def stock_table(rows, fields):
    frame = pd.DataFrame.from_records(rows, columns=fields).set_index('wind_code').sort_index()
    if not frame.index.is_unique or any(not isinstance(c, str) or not c.strip() for c in frame.index):
        raise ValueError('Radar stock_daily has duplicate or missing security codes')
    for field in ('pct_chg', 'amt', 'mkt_cap_ard', 'close'):
        if field in frame:
            numeric = pd.to_numeric(frame[field], errors='coerce')
            frame[field] = numeric.where(np.isfinite(numeric))
    return frame


def activity(frame):
    status = frame.trade_status.fillna('').astype(str).str.strip()
    suspended = status.str.contains('停牌|暂停|退市整理期停')
    return status.ne('') & ~suspended & frame.amt.gt(0)


def stock_outputs(day, sessions, load, breadth, sector_names, fetched_at):
    """load reads a verified, dated effective partition from the publication tree."""
    block, records = load(day, STOCK_FIELDS)
    f = stock_table(records, STOCK_FIELDS)
    active = activity(f)
    eligible = active & f.pct_chg.notna()
    returns = f.pct_chg.where(eligible)
    cap = f.mkt_cap_ard.where(eligible & f.mkt_cap_ard.gt(0))
    bounds = cap.dropna().quantile([.2, .4, .6, .8]).tolist() if cap.notna().any() else []
    size = cap.map(lambda x: 1 + bisect_left(bounds, x), na_action='ignore').astype('Int64')
    sector = f.sw_l1.astype('string').str.strip()
    sector = sector.where(eligible & sector.ne(''))

    # A missing scheduled day stays in its window. Never borrow a sixth older return.
    sources, day_returns, day_amounts = [], {}, {}
    for d in sessions:
        if d == day:
            obs, h, traded = block, f, active
        else:
            obs, rows = load(d, HISTORY_FIELDS)
            h = stock_table(rows, HISTORY_FIELDS)
            traded = activity(h)
        sources.append({'trade_date': d, 'status': obs['status'], 'source': obs['source']})
        day_returns[d] = h.pct_chg.where(traded & h.pct_chg.gt(-100))
        day_amounts[d] = h.amt.where(traded)
    window = sessions[-5:]
    history = pd.DataFrame({d: day_returns[d] for d in window}, index=f.index)
    ret5 = ((1 + history / 100).prod(axis=1, min_count=5) - 1) * 100
    former = pd.DataFrame({d: day_amounts[d] for d in sessions if d != day}, index=f.index)
    mean_amount = former.sum(axis=1, min_count=5) / 5
    ratio = f.amt.where(eligible) / mean_amount

    rows = f[['trade_status', 'close', 'pct_chg', 'amt', 'mkt_cap_ard', 'sw_l1']].copy()
    status = f.trade_status.fillna('').astype(str).str.strip()
    rows['exclusion'] = np.select(
        [status.eq(''), status.str.contains('停牌|暂停|退市整理期停'),
         f.amt.isna() | f.amt.le(0), f.pct_chg.isna()],
        ['missing_trade_status', 'suspended', 'no_positive_amount', 'missing_return'], default='')
    rows['cap_quintile'] = size
    rows['ret_5d_pct'] = ret5
    for n, values in [(1, returns), (5, ret5)]:
        for name, groups in [('industry', sector), ('size', size)]:
            med = values.groupby(groups).transform('median').where(values.notna())
            rows[f'{name}_median_{n}d_pct'] = med
            rows[f'excess_{name}_{n}d_pp'] = values - med
    rows['amount_vs_prev5_mean'] = ratio
    rows.index.name = 'wind_code'
    rows = rows.reset_index()

    coverage = {
        'source_rows': len(rows), 'traded_rows': int(active.sum()), 'valid_returns': int(eligible.sum()),
        'up': int(returns.gt(0).sum()), 'down': int(returns.lt(0).sum()), 'flat': int(returns.eq(0).sum()),
        'turnover_cny': float(f.amt[active].sum()) if active.any() else None,
        'industry_comparable': int(rows.excess_industry_1d_pp.count()),
        'size_comparable': int(rows.excess_size_1d_pp.count()),
        'both_comparable': int(rows[['excess_industry_1d_pp', 'excess_size_1d_pp']].notna().all(axis=1).sum()),
        'valid_5d_returns': int(ret5.count()), 'valid_turnover_ratios': int(ratio.count()),
        'exclusions': rows.exclusion[rows.exclusion.ne('')].value_counts().sort_index().to_dict(),
    }
    counts = {'member_count': 'source_rows', 'traded_count': 'traded_rows', 'return_count': 'valid_returns',
              'up_count': 'up', 'down_count': 'down', 'flat_count': 'flat', 'turnover_cny': 'turnover_cny'}
    breadth = breadth or {}
    mismatches = [k for k, v in counts.items() if breadth.get(k) is not None
                  and (coverage[v] is None or not math.isclose(breadth[k], coverage[v], abs_tol=.01, rel_tol=1e-12))]
    expected = f.universe_expected.dropna().unique().tolist()
    coverage['expected_members'] = expected[0] if len(expected) == 1 else None
    if len(expected) > 1 or (expected and expected[0] != len(rows)):
        mismatches.append('universe_expected')
    comparison = ('mismatch' if mismatches else 'matched' if all(breadth.get(k) is not None for k in counts)
                  else 'incomplete')
    scan = 'computed'
    if not block['source']:
        scan = 'missing'
    elif (not eligible.any() or block['status'] not in ('complete', 'baseline') or mismatches
          or comparison != 'matched' or not coverage['both_comparable']):
        scan = 'partial'

    # Keep exact observed values; compact derived fields only after ranking on unrounded data.
    derived = [c for c in rows if c.startswith(('industry_median_', 'size_median_', 'excess_', 'ret_5d_', 'amount_vs_'))]
    pool = rows.amt.ge(MIN_TURNOVER) & rows.ret_5d_pct.notna() & rows.amount_vs_prev5_mean.notna()
    a, b = rows.excess_industry_1d_pp, rows.excess_size_1d_pp
    picks = []
    pool_counts = {'eligible_with_both_peers_amount_and_history': int((pool & a.notna() & b.notna()).sum())}
    for direction, mask in [('positive', (a >= MIN_EXCESS) & (b >= MIN_EXCESS)),
                            ('negative', (a <= -MIN_EXCESS) & (b <= -MIN_EXCESS))]:
        group = rows[pool & mask].sort_values(['amt', 'wind_code'], ascending=[False, True])
        pool_counts[direction] = len(group)
        if len(group):
            picks.append((direction, int(group.index[0])))
    rows[derived] = rows[derived].round(8)
    outputs, parts, examples = {}, [], []
    for i, path in enumerate(ROW_PATHS):
        start, stop = len(rows)*i//len(ROW_PATHS), len(rows)*(i+1)//len(ROW_PATHS)
        part = rows.iloc[start:stop]
        raw = part.to_csv(index=False, lineterminator='\n').encode('utf-8')
        outputs[path] = raw
        parts.append({**file_ref(path, raw), 'rows': len(part),
                      'first_code': part.wind_code.iloc[0] if len(part) else None,
                      'last_code': part.wind_code.iloc[-1] if len(part) else None})
        for direction, ix in picks:
            if start <= ix < stop:
                values = rows.loc[ix].astype(object)
                example = values.where(values.notna(), None).to_dict()
                examples.append({'direction': direction, **example, 'industry_name': sector_names.get(example['sw_l1']),
                                 'csv_path': path, 'csv_line': ix - start + 2})
    examples.sort(key=lambda row: row['direction'] != 'positive')
    known_times = [t for c in QUOTE_TIMES
                   for value in f[c].dropna().unique() if (t := fetched_at(value)) is not None]
    peer_groups = {}
    for label, groups in [('industry', sector), ('size', size)]:
        peer_frame = pd.DataFrame({'r1': returns, 'r5': ret5}).groupby(groups)
        stats = peer_frame.agg(n_1d=('r1', 'count'), median_1d_pct=('r1', 'median'),
                               n_5d=('r5', 'count'), median_5d_pct=('r5', 'median')).round(8)
        stats.index.name = 'group'
        stats = stats.reset_index().astype(object)
        peer_groups[label] = stats.where(stats.notna(), None).to_dict('records')
    summary = {
        'schema_version': 1, 'trade_date': day, 'status': scan,
        'source': block['source'], 'source_status': block['status'], 'reason': block['reason'],
        'latest_quote_fetch_bjt': max(known_times).isoformat() if known_times else None,
        'coverage': coverage, 'breadth_check': {'status': comparison, 'mismatches': mismatches},
        'method': {'eligible': '交易状态已知、非停牌、成交额为正且日收益有效。各缺失行业留空。',
                   'peer_groups': '当日申万一级及当日有效正总市值五分位分别取等权中位数。分位边界相等归低组。',
                   'size_boundaries_cny': bounds,
                   'history': '五日收益连乘五个交易日的有效日收益。成交额倍数用此前五个交易日有效成交额均值。缺一期留空。',
                   'return_window': window, 'previous_amount_window': [d for d in sessions if d != day],
                   'leads': '五日收益及成交额倍数可算、当日成交额至少 1 亿元。相对两组同时高于或低于中位数至少 5 个百分点，各取成交额最大一只，同额按代码升序。线索须核发行人披露。',
                   'minimum_amount_cny': MIN_TURNOVER, 'minimum_excess_pp': MIN_EXCESS},
        'peer_groups': peer_groups, 'lead_pool_counts': pool_counts, 'leads': examples, 'stock_partitions': sources,
        'row_format': 'UTF-8 CSV, header on line 1. Empty exclusion means eligible. Other blank values are missing. pct and pp use percent scale. amt and mkt_cap_ard use CNY. One row per source security, sorted by Wind code.',
        'row_parts': parts,
    }
    outputs[STOCK_PATH] = (json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    return outputs
