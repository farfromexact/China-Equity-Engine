"""Coverage of dated margin disclosures. The prior eligible universe is a proxy."""
MARKETS = ('SH', 'SZ', 'BJ')
MIN_COVERAGE = .98
LOCAL_MARGIN = '本地重算两融覆盖与可比指标'
MODULE = 'margin_financing'


def current_check(store, day):
    """Fast path for other terminals. A new stock partition invalidates the proof."""
    entry = store.status(MODULE, day)
    check = entry.get('margin_coverage', {})
    stock = store.status('stock_daily', day)
    if (check.get('version') == 1 and stock.get('sha256') and check.get('stock_sha256') == stock['sha256']
            and check.get('observed') == stock.get('observed', {}).get('mrg_long_bal', 0)
            and check.get('edb') == bool(entry.get('observed', {}).get('margin_combined_cny'))):
        return check
    return None


def reference_day(store, day):
    """Skip consecutive partial disclosures, even if EDB has already arrived."""
    for prior in reversed(store.dates('stock_daily')):
        if prior >= day:
            continue
        check = current_check(store, prior)
        if check:
            if check['ok']:
                return prior
            continue
        entry = store.status(MODULE, prior)
        if entry.get('status') in ('deferred', 'partial') or entry.get('margin_coverage'):
            continue
        if prior <= store.cutoff or entry.get('status') == 'complete':
            return prior
    return None


def expected_codes(store, day, stocks, *, previous=None):
    """Restrict follow-up requests to missing, previously eligible listed names."""
    codes = set(stocks.wind_code)
    ref = reference_day(store, day)
    if not ref:
        return codes
    prior = (previous[1] if previous is not None and ref == previous[0]
             else store.frame('stock_daily', ref, ['wind_code', 'mrg_long_bal']))
    members = set(prior.loc[prior.mrg_long_bal.ge(0), 'wind_code'])
    if 'universe_expected' in stocks and stocks.universe_expected.gt(len(stocks)).any():
        return members or codes
    return (members & codes) or codes


def audit_margin(store, day, window, retry):
    """Only open legacy or changed source partitions. Never repeat a same-stage probe."""
    entry = store.status(MODULE, day)
    if not entry.get('path') or not store.path('stock_daily', day):
        return
    check = current_check(store, day)
    checked = window and entry.get('checked_window_bjt') == window and not retry
    if check:
        if not check['ok'] or not check['edb']:
            return None if checked else '两融披露待补'
        if entry.get('status') != 'complete':
            return LOCAL_MARGIN
        return
    if checked:
        return LOCAL_MARGIN
    if not entry.get('observed', {}).get('margin_combined_cny'):
        return '市场两融总额待补'
    stocks = store.frame('stock_daily', day, ['wind_code', 'mrg_long_bal', 'universe_expected']).set_index('wind_code', drop=False)
    expected = expected_codes(store, day, stocks)
    if not scope_coverage(stocks, expected, whole=True)['margin_coverage_ok']:
        return '逐股融资余额覆盖不足'
    return LOCAL_MARGIN


def scope_coverage(group, expected, *, whole=False):
    """Compare the same codes within each exchange, not the size of the all-A list."""
    observed = set(group.index[group.mrg_long_bal.ge(0)])
    eligible = expected if whole else expected.intersection(group.index)
    result = {}
    ok = bool(observed) and not (whole and 'universe_expected' in group
                                 and group.universe_expected.gt(len(group)).any())
    for market in MARKETS:
        prefix = 'margin_' + market.lower() + '_'
        prior = {c for c in eligible if c.endswith('.' + market)}
        result[prefix+'expected'] = len(prior)
        result[prefix+'observed'] = sum(c.endswith('.' + market) for c in observed)
        matched = len(observed & prior)
        result[prefix+'matched'] = matched
        if matched < MIN_COVERAGE * len(prior):
            ok = False
    result['margin_coverage_ok'] = ok
    return result


def coverage_metadata(store, day, frame, reference):
    """Classify the two independent sources and keep a small reusable audit."""
    main = frame[frame.scope.eq('ALL_A')]
    row = main.iloc[0] if len(main) else {}
    edb = frame.loc[frame.scope.eq('EDB_M0075992')]
    total = bool(len(edb) and edb.margin_combined_cny.gt(0).any())
    markets = {}
    problems = []
    for market in MARKETS:
        prefix = 'margin_' + market.lower() + '_'
        counts = {k: int(row.get(prefix+k, 0)) for k in ('observed', 'expected', 'matched')}
        markets[market] = counts
        if counts['matched'] < MIN_COVERAGE * counts['expected']:
            problems.append(f"{market} {counts['matched']}/{counts['expected']}")
    ok = bool(row.get('margin_coverage_ok', False))
    if not ok and not problems:
        problems.append('逐股融资余额覆盖不足')
    if not total:
        problems.append('市场两融总额待披露')
    check = dict(version=1, stock_sha256=store.status('stock_daily', day).get('sha256'),
                 reference_date=reference, ok=ok, edb=total, exchanges=markets,
                 observed=int(row.get('mrg_long_bal_observed', 0)))
    return check, 'complete' if ok and total else 'deferred', '，'.join(problems)
