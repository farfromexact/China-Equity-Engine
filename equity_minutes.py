"""Reconcile the two Wind names for open interest on intraday futures bars."""

FUTURES_MINUTES = ('futures_intraday_5m', 'futures_intraday_30m')


def normalize_positions(frame):
    """Keep the native oi column and fill the standard position column only."""
    if 'oi' not in frame:
        return frame
    if 'position' not in frame:
        return frame.assign(position=frame['oi'])
    position, oi = frame['position'], frame['oi']
    conflicts = position.notna() & oi.notna() & position.ne(oi)
    if conflicts.any():
        raise ValueError('Conflicting futures minute position and oi values')
    return frame.assign(position=position.fillna(oi))


def needs_position_repair(module, entry):
    observed = entry.get('observed', {})
    return (module in FUTURES_MINUTES and observed.get('oi', 0) > 0
            and observed.get('position', 0) < entry.get('rows', 0))


def check_positions(positions, reference, label):
    """Only compare observations that exist on both sides."""
    common = positions.dropna().index.intersection(reference.dropna().index)
    if positions.loc[common].ne(reference.loc[common]).any():
        raise ValueError(f'Conflicting futures positions against {label}')


def repair_positions(store, module, day):
    """Materialize an old oi-only partition using its original observations."""
    entry = store.status(module, day)
    if not needs_position_repair(module, entry):
        return 0
    frame = store.frame(module, day)
    if frame['position'].count() <= entry['observed'].get('position', 0):
        return 0

    keys = ['timestamp_bjt', 'wind_code']
    other = next(name for name in FUTURES_MINUTES if name != module)
    peer = store.frame(other, day, [*keys, 'position'])
    check_positions(frame.set_index(keys)['position'], peer.set_index(keys)['position'], other)
    daily = store.frame('futures_daily', day, ['wind_code', 'oi'])
    close = frame.loc[frame['timestamp_bjt'].eq(day + 'T15:00:00+08:00')]
    check_positions(close.set_index('wind_code')['position'], daily.set_index('wind_code')['oi'], 'daily oi')

    return store.put(module, day, frame, entry['keys'], status=entry['status'],
                     reason=entry.get('reason', ''), checked_window=entry.get('checked_window_bjt'),
                     replace_rows=True, expected_entry=entry)
