"""Find and repair missing daily option observations without rebuilding the directory."""
from collections import defaultdict
from functools import partial

import pandas as pd

from equity_stock_repair import valid_quote, wss_patch


GREEKS = ('delta', 'gamma', 'vega', 'theta')
QUOTE_FIELDS = ('close', 'volume', 'oi', 'us_impliedvol', *GREEKS)
OPTION_REPAIR_COLUMNS = ('date', 'wind_code', 'underlying', 'expiry', *QUOTE_FIELDS)

# Deep in-the-money trades can have no vendor IV even on a fully published day.
# Measure outages separately for each underlying, never against the entire market.
MIN_COVERAGE = {'us_impliedvol': 0.90, **dict.fromkeys(GREEKS, 0.95)}


def _gaps_by_underlying(frame, confirm_closes=False):
    if frame.empty:
        return
    quotes = frame.reindex(columns=OPTION_REPAIR_COLUMNS).dropna(subset=['wind_code', 'underlying'])
    dates = pd.to_datetime(quotes['date'], errors='coerce')
    expiry = pd.to_datetime(quotes['expiry'], errors='coerce')
    quotes = quotes.loc[expiry.isna() | dates.lt(expiry)].reset_index(drop=True)
    if quotes.empty:
        return
    valid = pd.DataFrame({
        field: quotes[field].map(partial(valid_quote, field))
        for field in QUOTE_FIELDS
    })
    traded = valid.volume & pd.to_numeric(quotes.volume, errors='coerce').gt(0)
    active = traded & valid.close
    unquoted = ~valid[['close', 'volume', 'oi']].any(axis=1)
    missing = ~valid
    missing['close'] &= traded | unquoted | confirm_closes
    # Only priced trades trigger chain-wide retries. Include missing risk fields
    # when fetching an absent traded close, even if the chain has no prices yet.
    risk = valid[list(MIN_COVERAGE)].astype(float).where(active, axis=0)
    coverage = risk.groupby(quotes.underlying).transform('mean')
    outages = coverage.lt(pd.Series(MIN_COVERAGE), axis='columns')
    for field in MIN_COVERAGE:
        missing[field] &= missing['close'] | outages[field]
    # On the trade date, include untraded reference closes only with an outage.
    missing['close'] |= outages.any(axis=1) & ~valid.close

    for _, group in quotes[missing.any(axis=1)].groupby('underlying'):
        gaps = {}
        for field in QUOTE_FIELDS:
            codes = group.loc[missing.loc[group.index, field], 'wind_code']
            if len(codes):
                gaps[field] = sorted(codes)
        yield gaps


def option_gaps(frame, *, confirm_closes=False):
    """Return the codes to request per Wind field for one source date."""
    result = defaultdict(list)
    for gaps in _gaps_by_underlying(frame, confirm_closes):
        for field, codes in gaps.items():
            result[field].extend(codes)
    return dict(result)


def repair_options(src, frame, *, confirm_closes=False):
    """Fetch only missing cells and keep field-level evidence for each returned value."""
    if frame.empty:
        return pd.DataFrame()
    if not frame['date'].eq(src.d).fillna(False).all() or frame.wind_code.duplicated().any():
        raise ValueError('Wrong date or duplicate option contract in repair input')
    patches = [wss_patch(src, gaps) for gaps in _gaps_by_underlying(frame, confirm_closes)]
    return pd.concat(patches, ignore_index=True) if patches else pd.DataFrame()
