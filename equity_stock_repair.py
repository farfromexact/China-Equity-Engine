"""Fill missing Wind observations without replacing the original quote or its receipt."""
from collections import defaultdict
from math import isfinite
from numbers import Real

import pandas as pd


def _missing_codes(frame, fields, eligible):
    gaps = {}
    for field in fields:
        missing = eligible & frame[field].isna() if field in frame else eligible
        codes = frame.loc[missing, 'wind_code'].dropna().unique()
        if len(codes):
            gaps[field] = sorted(codes)
    return gaps


def stock_gaps(frame):
    if frame.empty:
        return {}
    # Rows with no primary quote are already handled by Source.stock().
    quoted = frame.reindex(columns=['pct_chg', 'amt']).notna().any(axis=1)
    return _missing_codes(frame, ('mkt_cap_ard', 'maxupordown'), quoted)


def sector_gaps(frame):
    if frame.empty:
        return {}
    fields = ('pct_chg', 'amt', 'turn')
    quoted = frame.reindex(columns=fields).notna().any(axis=1)
    # An inactive industry can retain an old close indefinitely. Legacy rows
    # without constituent coverage can only be identified by quote fields.
    if 'observed_members' in frame:
        quoted |= frame['observed_members'].gt(0).fillna(False)
    elif 'close' in frame:
        quoted |= frame['close'].gt(0).fillna(False)
    return _missing_codes(frame, fields, quoted)


def valid_quote(field, value):
    if isinstance(value, bool) or not isinstance(value, Real) or not isfinite(value):
        return False
    if field in ('mkt_cap_ard', 'close', 'us_impliedvol'):
        return value > 0
    if field in ('amt', 'turn', 'oi', 'volume', 'gamma', 'vega') or field.startswith(('mrg_', 'margin_')):
        return value >= 0
    if field == 'maxupordown':
        return value in (-1, 0, 1)
    if field == 'delta':
        return abs(value) <= 1
    return True


def wss_patch(src, gaps, *, options=''):
    """Request exactly the missing cells, batching codes with the same missing fields."""
    by_code = defaultdict(list)
    for field, codes in gaps.items():
        for code in dict.fromkeys(codes):
            by_code[code].append(field)
    groups = defaultdict(list)
    for code, fields in sorted(by_code.items()):
        groups[tuple(fields)].append(code)

    rows = []
    for fields, codes in groups.items():
        quotes = src.wss(codes, list(fields), options) if options else src.wss(codes, list(fields))
        if quotes.empty:
            continue
        if quotes['wind_code'].duplicated().any() or not quotes['wind_code'].isin(codes).all():
            raise ValueError('Wind returned duplicate or unexpected repair codes')
        if not quotes['date'].eq(src.d).fillna(False).all():
            raise ValueError('Wrong source date in Wind repair quotes')
        for quote in quotes.to_dict('records'):
            request = quote.get('request_id')
            fetched = quote.get('fetched_at_bjt')
            if pd.isna(request) or pd.isna(fetched) or not request or not fetched:
                continue
            patch = {}
            for field in fields:
                value = quote.get(field)
                if valid_quote(field, value):
                    patch[field] = value
                    patch[field + '_request_id'] = request
                    patch[field + '_fetched_at_bjt'] = fetched
            if patch:
                rows.append(dict(date=src.d, wind_code=quote['wind_code'], **patch))
    return pd.DataFrame(rows)


def repair_quotes(src, module, frame):
    if len(frame) and not frame['date'].eq(src.d).fillna(False).all():
        raise ValueError('Wrong source date in repair target')
    if module == 'stock_daily':
        return wss_patch(src, stock_gaps(frame), options=';industryType=1')
    if module != 'sector_rotation':
        raise ValueError(f'Unsupported quote module: {module}')
    patch = wss_patch(src, sector_gaps(frame))
    if patch.empty:
        return patch
    return patch.merge(frame[['date', 'wind_code', 'level']], on=['date', 'wind_code'],
                       how='left', validate='one_to_one')
