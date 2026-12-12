"""Compare real index futures across consecutive Wind trading sessions."""
import math
import re

import pandas as pd

from equity_collect import FUT_FIELDS, Source


DAILY = 'futures_daily'
BASIS = 'futures_basis_spread'
RECHECK = '期指结算价跨日冲突待确认'
LOCAL_CHECK = '本地更新期指结算核对状态'
CONTRACT = re.compile(r'I[CFHM]\d{4}\.CFE')


def positive(value):
    return pd.notna(value) and math.isfinite(value) and value > 0


def same_price(left, right):
    return math.isclose(left, right, rel_tol=0, abs_tol=1e-8)


def prices(store, day):
    rows = store.frame(DAILY, day, ['wind_code', 'settle', 'pre_settle'])
    return {r.wind_code: (r.settle, r.pre_settle) for r in rows.itertuples(index=False)}


def comparable(today, following):
    """A new or expired contract has no counterpart. Never match by maturity slot."""
    return {code: following[code][1] for code, (settle, _) in today.items()
            if code in following and CONTRACT.fullmatch(code) and positive(settle)
            and positive(following[code][1])}


def current_check(store, day, following, window, retry):
    # Replacing the source partition drops its check. Replacing the next one
    # invalidates the other side, even when another terminal supplied the update.
    check = store.status(DAILY, day).get('settlement_check', {})
    return (check.get('next_date') == following
            and check.get('next_sha256') == store.status(DAILY, following).get('sha256')
            and (not check.get('pending') or
                 (window and not retry and check.get('checked_window_bjt') == window)))


def audit_settlements(store, sessions, recent, add, window, retry, single):
    """Share the existing missing-settle pass. Open each needed partition once."""
    after = dict(zip(sessions, sessions[1:]))
    targets = set(recent)
    if not single:
        targets.update(day for day, row in store.state['modules'].get(DAILY, {}).items()
                       if row.get('settlement_check', {}).get('pending') and day in after)
    cache = {}

    def read(day):
        if day not in cache:
            cache[day] = prices(store, day)
        return cache[day]

    for day in sorted(targets):
        if not store.path(DAILY, day):
            continue
        following = after.get(day)
        checked = following and current_check(store, day, following, window, retry)
        if checked and store.status(DAILY, day)['settlement_check'].get('valid_settle'):
            continue
        today = read(day)
        if any(not positive(value) for value, _ in today.values()):
            add(day, DAILY, '期指结算价缺失或无效')
        if checked or not following or not store.path(DAILY, following):
            continue
        reference = comparable(today, read(following))
        if any(not same_price(today[code][0], value) for code, value in reference.items()):
            add(day, DAILY, RECHECK)
        elif reference.keys() & set(store.status(DAILY, day).get('settlement_check', {}).get('pending', ())):
            add(day, DAILY, LOCAL_CHECK)


def confirmed_quotes(src, conflicts):
    """Force one dated, single-field WSD batch for just the differing contracts."""
    old = src.store.frame(DAILY, src.d).set_index('wind_code')
    replies = src.daily_quotes(dict.fromkeys(conflicts, ['settle']), old, FUT_FIELDS.split(','))
    confirmed = {}
    for code, row in replies.items():
        if not (row.get('settle_request_id') and row.get('settle_fetched_at_bjt')
                and positive(row['settle']) and same_price(row['settle'], conflicts[code])):
            continue
        prior = old.loc[code]
        if pd.isna(prior.get('settle_original')):
            row['settle_original'] = prior.settle
            for suffix in ('request_id', 'fetched_at_bjt'):
                for prefix in ('settle_', 'legacy_', ''):
                    value = prior.get(prefix + suffix)
                    if pd.notna(value):
                        row['settle_original_' + suffix] = value
                        break
        confirmed[code] = row
    return confirmed


def apply_quotes(store, day, following, conflicts, confirmed):
    # Only the copied price and its provenance change. Basis and spreads use close.
    for module in (DAILY, BASIS):
        if not store.path(module, day):
            continue
        keys = ['date', 'wind_code']
        patch = pd.DataFrame(confirmed.values())
        if module == DAILY:
            patch['settle_verified_next_date'] = following
            patch['settle_verified_pre_settle'] = patch.wind_code.map(conflicts)
        else:
            existing = store.frame(module, day, ['wind_code'])
            patch = patch.loc[patch.wind_code.isin(existing.wind_code),
                              [c for c in patch if not c.startswith('settle_original')]]
        if not patch.empty:
            entry = store.status(module, day)
            store.put(module, day, patch, keys, status=entry.get('status', 'complete'),
                      reason=entry.get('reason', ''), checked_window=entry.get('checked_window_bjt'))


def reconcile(store, api, sessions, targets, asof, window, retry, timing):
    """Run after daily collection, so a newly received pre_settle is used immediately."""
    after = dict(zip(sessions, sessions[1:]))
    for day in sorted(targets, reverse=True):
        following = after.get(day)
        if not store.path(DAILY, day):
            continue
        if not following or not store.path(DAILY, following):
            store.status(DAILY, day).setdefault('settlement_check', {'status': 'awaiting_next_session'})
            continue
        if current_check(store, day, following, window, retry):
            continue
        with timing.stage('settlement', day=day, next_date=following) as event:
            today = prices(store, day)
            reference = comparable(today, prices(store, following))
            conflicts = {c: v for c, v in reference.items() if not same_price(today[c][0], v)}
            previous = store.status(DAILY, day).get('settlement_check', {})
            confirmed = {}
            if conflicts:
                src = Source(api, store, day, asof)
                confirmed = confirmed_quotes(src, conflicts)
                if confirmed:
                    apply_quotes(store, day, following, conflicts, confirmed)
            unresolved = set(previous.get('pending', ())) - reference.keys()
            pending = sorted(unresolved | (conflicts.keys() - confirmed.keys()))
            for module in (DAILY, BASIS):
                row = store.status(module, day)
                if pending and (row.get('status', 'complete') == 'complete' or row.get('reason') == RECHECK):
                    if store.path(module, day):
                        store.mark(module, day, 'deferred', RECHECK, checked_window=window)
                elif not pending and row.get('reason') == RECHECK:
                    store.mark(module, day, 'complete')
            # Written in the same Store.batch as both partitions. A clean check
            # survives future runs and never turns the newest day into a fetch.
            check = dict(status='pending' if pending else 'compared',
                         next_date=following, next_sha256=store.status(DAILY, following).get('sha256'),
                         valid_settle=all(positive(v) for v, _ in today.values()),
                         compared=len(reference), pending=pending)
            if pending:
                check['checked_window_bjt'] = window
            store.status(DAILY, day)['settlement_check'] = check
            event.update(compared=len(reference), conflicts=len(conflicts), revised=len(confirmed), pending=len(pending))
            print(f'{day} 期指结算与 {following} 前结算核对 {len(reference)} 条，'
                  f'冲突 {len(conflicts)} 条，修订 {len(confirmed)} 条，待确认 {len(pending)} 条。', flush=True)
