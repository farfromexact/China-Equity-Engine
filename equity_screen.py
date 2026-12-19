"""Build the offline Radar projection from one candidate publication tree."""
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import math
from pathlib import PurePosixPath

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from equity_collect import INDICES
from equity_margin import MARKETS
from equity_research import EXTRA_MODULES, research_context
from equity_stock_screen import STOCK_OUTPUTS, STOCK_PATH, file_ref, stock_outputs
from equity_store import BASE, ROOT


SCREEN_PATH = 'data/chat/radar_screen.json'
RADAR_MANIFEST_PATH = 'data/chat/radar_manifest.json'
SOURCE_MANIFEST = 'data/manifest.json'
SCHEMA_VERSION = 1
BJT = timezone(timedelta(hours=8))
BASE_PATH = BASE.relative_to(ROOT).as_posix()
INDEX = ('wind_code', 'name', 'close', 'pct_chg', 'turn')
BREADTH = ('scope', 'member_count', 'traded_count', 'return_count', 'up_count',
           'down_count', 'flat_count', 'turnover_cny')
STYLE = tuple(f'small_minus_large_{n}d_pp' for n in (1, 5, 20))
DRILLDOWN = {
    'sector_rotation': ('fetched_at_bjt', ('pct_chg', 'turn', 'amt')),
    'etf_flow': ('fetched_at_bjt', ('unit_total', 'nav', 'estimated_net_creation_cny')),
    'margin_financing': ('latest_fetch_bjt', ('mrg_long_bal', 'margin_combined_cny')),
}
SCREEN_MODULES = {'index_daily', 'market_breadth', 'analysis/style_relative_performance', 'stock_daily', *DRILLDOWN}
ONSHORE_MODULES = SCREEN_MODULES | {'stock_daily', 'futures_daily', 'options_surface', 'cffex_member_positions'}
UNITS = {
    'close': 'index_points', 'pct_chg': 'percent', 'turn': 'percent',
    'member_count': 'securities', 'traded_count': 'securities', 'return_count': 'securities',
    'up_count': 'securities', 'down_count': 'securities', 'flat_count': 'securities',
    'turnover_cny': 'CNY', **dict.fromkeys(STYLE, 'percentage_points'),
}


def json_bytes(obj):
    # Preserve the v1 prefix and compact one research section per line for text readers.
    context = obj.get('research_context')
    base = obj if context is None else {k: v for k, v in obj.items() if k != 'research_context'}
    text = json.dumps(base, indent=2, ensure_ascii=False, allow_nan=False)
    if context is not None:
        sections = [json.dumps(k) + ': ' + json.dumps(v, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
                    for k, v in context.items()]
        text = text[:-2] + ',\n  "research_context": {\n    ' + ',\n    '.join(sections) + '\n  }\n}'
    return (text + '\n').encode('utf-8')


def registered(payload):
    return {'schema_version': SCHEMA_VERSION, 'path': SCREEN_PATH, 'sha256': sha256(payload).hexdigest()}


def radar_manifest(payload):
    screen = json.loads(payload)
    # The daily inputs establish a trading date. Their fetch times do not date a market snapshot.
    return json_bytes({'schema_version': SCHEMA_VERSION, 'domain': 'equity',
                       'trade_date': screen['as_of_trade_date'], 'as_of': None,
                       'screen': {'path': SCREEN_PATH, 'bytes': len(payload),
                                  'sha256': registered(payload)['sha256']},
                       'source_manifest': SOURCE_MANIFEST})


def outputs_for(state, read, *, research=True, extended=True):
    stocks = {}
    payload = build_screen(state, read, stocks, research=research, extended=extended)
    artifacts = {**state.get('artifacts', {}), 'equity_screen': registered(payload)}
    manifest = json.dumps({**state, 'artifacts': artifacts}, indent=2, ensure_ascii=False).encode('utf-8')
    return {**stocks, SCREEN_PATH: payload, RADAR_MANIFEST_PATH: radar_manifest(payload), SOURCE_MANIFEST: manifest}


def working_reader(root):
    def read(path):
        file = root/path
        return file.read_bytes() if file.is_file() else None
    return read


def validate_screen(root, state):
    """Allow pre-Radar revisions. A registered pair must match the effective source data."""
    read = working_reader(root)
    pointer = state.get('artifacts', {}).get('equity_screen')
    if pointer is None and read(SCREEN_PATH) is None and read(RADAR_MANIFEST_PATH) is None:
        return
    published = read(SCREEN_PATH)
    has_stock = any((root / path).is_file() for path in STOCK_OUTPUTS)
    stocks = {} if has_stock or (published and 'stock_screen' in json.loads(published)) else None
    research = bool(published and 'research_context' in json.loads(published))
    extended = bool(research and 'units_version' in json.loads(published)['research_context'])
    expected = build_screen(state, read, stocks, research=research, extended=extended)
    if (pointer != registered(expected) or read(SCREEN_PATH) != expected
            or read(RADAR_MANIFEST_PATH) != radar_manifest(expected)
            or any(read(path) != raw for path, raw in (stocks or {}).items())):
        raise ValueError('Radar summary, registration or public manifest differs from the effective partitions')


def verified_bytes(read, path, expected):
    raw = read(path)
    if raw is None or sha256(raw).hexdigest() != expected:
        raise ValueError(f'Missing or incorrect SHA-256 for Radar input: {path}')
    return raw


def baseline_entries(read, day):
    """Use the inventory of this very tree, including its pinned partition digests."""
    raw = read(f'{BASE_PATH}/manifest.json')
    if raw is None:
        return {}
    inventory = json.loads(raw)['inventory']
    path = f"{BASE_PATH}/{inventory['file']}"
    data = verified_bytes(read, path, inventory['sha256'])
    table = pq.ParquetFile(pa.BufferReader(data)).read(
        columns=['module', 'source_date', 'path', 'sha256', 'rows'])
    rows = table.filter(pc.and_(pc.less_equal(table['source_date'], date.fromisoformat(day)),
                                pc.is_in(table['module'], value_set=pa.array(sorted(SCREEN_MODULES | EXTRA_MODULES))))).to_pylist()
    entries = {(r['module'], str(r['source_date'])): r for r in rows}
    reference = table.filter(pc.equal(table['module'], 'reference/cross_asset_units')).to_pylist()
    if len(reference) > 1:
        raise ValueError('Ambiguous cross_asset_units inventory')
    if reference:
        entries['reference/cross_asset_units', 'static'] = reference[0]
    return entries


def cross_units(baseline, read):
    entry = baseline.get(('reference/cross_asset_units', 'static'))
    if entry is None:
        return {}, None
    if entry['path'] != 'reference/cross_asset_units/part-00000.parquet':
        raise ValueError('Unexpected cross_asset_units partition')
    path = BASE_PATH + '/' + entry['path']
    data = verified_bytes(read, path, entry['sha256'])
    rows = pq.ParquetFile(pa.BufferReader(data)).read(columns=['wind_code','name','unit']).to_pylist()
    meta = {row['wind_code']: row for row in rows}
    if len(meta) != len(rows) or len(rows) != entry['rows'] or None in meta:
        raise ValueError('Invalid cross_asset_units rows')
    return meta, {'path': path, 'sha256': entry['sha256']}


def section_source(state, baseline, read, module, day, columns=None, *, acquisition=False):
    live = state['modules'].get(module, {}).get(day, {})
    entry = live if live.get('path') else baseline.get((module, day))
    block = {
        'source_date': None, 'acquired_at_bjt': None, 'acquired_at_basis': None,
        'status': live.get('status', 'baseline' if entry else 'missing'),
        'reason': live.get('reason', ''), 'source': None, 'coverage': {}, 'gaps': [],
    }
    if live.get('checked_window_bjt'):
        block['checked_window_bjt'] = live['checked_window_bjt']
    if not entry:
        block['gaps'].append('No effective partition for the requested trade date.')
        return block, []
    is_live = entry is live
    relative = entry['path']
    filename = f"part-{entry['sha256'][:20]}.parquet" if is_live else PurePosixPath(relative).name
    if relative != f'{module}/trade_date={day}/{filename}' or not filename.endswith('.parquet'):
        raise ValueError(f'Invalid Radar partition path: {relative}')
    path = ('data' if is_live else BASE_PATH) + '/' + relative
    data = verified_bytes(read, path, entry['sha256'])
    parquet = pq.ParquetFile(pa.BufferReader(data), page_checksum_verification=True)
    selected = None if columns is None else [c for c in ('date', *columns) if c in parquet.schema_arrow.names]
    times = []
    if acquisition:
        for name in parquet.schema_arrow.names:
            if (name in ('fetched_at_bjt', 'wss_quote_fetched_at_bjt') or
                    (name.endswith('_fetched_at_bjt') and
                     (columns is None or name.removesuffix('_fetched_at_bjt') in columns))):
                times.append(name)
        if selected is not None:
            selected.extend(name for name in times if name not in selected)
    table = parquet.read(columns=selected)
    if (table.num_rows != entry['rows'] or 'date' not in table.column_names
            or any(str(d) != day for d in pc.unique(table['date']).to_pylist())):
        raise ValueError(f'Incorrect row count or trade date for {path}')
    block.update(source_date=day, source={'module': module, 'path': path, 'sha256': entry['sha256']})
    if acquisition:
        # WSS repairs can arrive later than the row timestamp. Compare aware times only.
        latest = {}
        for name in times:
            col = table[name]
            values = [pc.max(col).as_py()] if pa.types.is_timestamp(col.type) else pc.unique(col).to_pylist()
            stamp = max((t for v in values if (t := fetched_at(v)) is not None), default=None)
            if stamp:
                latest[name] = stamp.isoformat()
        block['latest_by_field_bjt'] = latest
        block['acquired_at_bjt'] = max(latest.values(), default=None)
        table = table.drop([c for c in times if module != 'cross_asset' or c != 'fetched_at_bjt'])
    return block, table.to_pylist()


def fetched_at(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime) and value.utcoffset() is not None:
        return value.astimezone(BJT)
    return None


def observed_value(row, field):
    value = row.get(field)
    return None if isinstance(value, float) and not math.isfinite(value) else value


def describe(block, rows, fields, time_field, partition_rows, *, check_each_row=True):
    observed = {field: sum(observed_value(row, field) is not None for row in rows) for field in fields}
    block['coverage'] = {'partition_rows': partition_rows, 'selected_rows': len(rows), 'observed': observed}
    for field, count in observed.items():
        if check_each_row and count < len(rows):
            block['gaps'].append(f'{field}: {count}/{len(rows)} observed')
    if time_field:
        sources = [time_field]
        if time_field == 'fetched_at_bjt':
            sources.extend(f + '_fetched_at_bjt' for f in fields
                           if any(row.get(f + '_fetched_at_bjt') for row in rows))
        latest = (max((t for field in sources if (t := fetched_at(row.get(field))) is not None),
                      default=None) for row in rows)
        timestamps = [value for value in latest if value is not None]
        block['coverage']['timestamp_rows'] = len(timestamps)
        block['acquired_at_basis'] = 'max(' + ', '.join(sources) + ') over selected rows with a source timestamp'
        if timestamps:
            block['acquired_at_bjt'] = max(timestamps).isoformat()
        if rows and len(timestamps) < len(rows):
            block['gaps'].append(f'{time_field}: {len(timestamps)}/{len(rows)} source timestamps')


def project(row, fields):
    return {f: observed_value(row, f) for f in fields}


def margin_source_current(state, day, check, *, legacy=False):
    stock = state['modules'].get('stock_daily', {}).get(day, {})
    digest = stock.get('sha256')
    verified = isinstance(digest, str) and len(digest) == 64 and all(c in '0123456789abcdef' for c in digest)
    # Reproduce the old equality rule only when checking a historical v1 projection.
    return (verified or legacy) and check.get('stock_sha256') == digest


def describe_margin(state, block, rows, *, legacy=False):
    """WSS groups and the dated EDB series have different coverage denominators."""
    groups = {row['scope']: row for row in rows}
    if len(groups) != len(rows):
        raise ValueError(f"Duplicate margin scope on {block['source_date']}")
    time_field, fields = DRILLDOWN['margin_financing']
    describe(block, rows, fields, time_field, len(rows), check_each_row=False)
    main = groups.get('ALL_A', {})
    day = block['source_date']
    entry = state['modules'].get('margin_financing', {}).get(day, {})
    check = entry.get('margin_coverage', {})
    current = margin_source_current(state, day, check, legacy=legacy)
    covered = current and main.get('margin_coverage_ok') is True and (legacy or check.get('ok') is True)
    balances = observed_value(main, 'mrg_long_bal_observed')
    exchanges = {
        market: {key: observed_value(main, f'margin_{market.lower()}_{key}')
                 for key in ('observed', 'expected', 'matched')}
        for market in MARKETS
    }
    block['coverage'].update(margin_coverage_ok=covered, mrg_long_bal_observed=balances,
                             by_exchange=exchanges, reference_date=check.get('reference_date'))
    if not current:
        block['gaps'].append('逐股分区已修订，两融覆盖和共同样本变动待重算。')
    elif not covered:
        block['gaps'].append('逐股融资余额覆盖不足，全市场变动待确认。')
    total = observed_value(groups.get('EDB_M0075992', {}), 'margin_combined_cny')
    edb_ok = total is not None and total > 0
    block['edb_status'] = 'available' if edb_ok else 'missing'
    if not edb_ok:
        block['gaps'].append('Wind EDB M0075992 当日两融余额待披露。')
    members = observed_value(main, 'comparable_members_1d') if current else None
    change = observed_value(main, 'comparable_net_financing_1d_cny')
    block['comparable_sample'] = {
        'members_1d': members,
        'net_financing_1d_cny': change if members and balances and 0 < members <= balances else None,
        'basis': '仅比较相邻交易日均有融资余额的同一批证券，变动仅代表共同样本，不能外推全市场。',
    }
    if block['status'] == 'complete' and not (covered and edb_ok):
        block['status'] = 'partial'
    block['latest_complete_date'] = block['source_date'] if block['status'] == 'complete' else None


def previous_margin(state, baseline, read, day, *, legacy=False):
    """Read only the most recent complete partition qualified by the manifest."""
    entries = state['modules'].get('margin_financing', {})
    previous = max((d for d, entry in entries.items()
                    if d < day and entry.get('path') and entry.get('status') == 'complete'
                    and entry.get('margin_coverage', {}).get('ok') is True
                    and entry['margin_coverage'].get('edb') is True
                    and margin_source_current(state, d, entry['margin_coverage'], legacy=legacy)), default=None)
    if previous:
        prior, rows = section_source(state, baseline, read, 'margin_financing', previous)
        describe_margin(state, prior, rows, legacy=legacy)
        if prior['latest_complete_date']:
            return prior
    return None


def build_screen(state, read, stock_files=None, *, research=True, extended=True):
    """read(repo_relative_path) returns bytes from one revision, or None if absent."""
    dates = [day for module, days in state['modules'].items() if module in ONSHORE_MODULES
             for day, row in days.items() if row.get('path') and row.get('rows', 0) > 0]
    day = max([state['base_cutoff'], *dates])
    baseline = baseline_entries(read, day)

    indices, ix = section_source(state, baseline, read, 'index_daily', day)
    ix = sorted(ix, key=lambda r: r['wind_code'])
    by_code = {r['wind_code']: r for r in ix}
    if len(by_code) != len(ix):
        raise ValueError(f'Duplicate index code on {day}')
    describe(indices, ix, INDEX, 'fetched_at_bjt', len(ix))
    indices['coverage']['expected_rows'] = len(INDICES)
    missing = sorted(set(INDICES) - by_code.keys())
    if missing:
        indices['gaps'].append('Missing index codes: ' + ', '.join(missing))
    indices['rows'] = [project(row, INDEX) for row in ix]

    breadth, groups = section_source(state, baseline, read, 'market_breadth', day)
    all_a = [r for r in groups if r['scope'] == 'ALL_A']
    if len(all_a) > 1:
        raise ValueError(f'Duplicate ALL_A on {day}')
    describe(breadth, all_a, BREADTH, 'latest_fetch_bjt', len(groups))
    breadth['row'] = project(all_a[0], BREADTH) if all_a else None
    if not all_a:
        breadth['gaps'].append('ALL_A row missing.')
    else:
        r = all_a[0]
        breadth['coverage']['expected_members'] = r.get('universe_expected')
        members, returns = r.get('member_count'), r.get('return_count')
        if r.get('universe_expected') is not None and members != r['universe_expected']:
            breadth['gaps'].append(f'member_count: {members}/{r["universe_expected"]} expected members')
        if members is not None and returns is not None and returns != members:
            breadth['gaps'].append(f'return_count: {returns}/{members} members with usable returns')

    style, styles = section_source(state, baseline, read, 'analysis/style_relative_performance', day)
    if len(styles) > 1:
        raise ValueError(f'Duplicate style observation on {day}')
    style_row = project(styles[0], STYLE) if styles else None
    if style_row:
        for n, field in zip((1, 5, 20), STYLE):
            source_field = f'ret_{n}d_pct'
            small = observed_value(by_code.get('000852.SH', {}), source_field)
            large = observed_value(by_code.get('000300.SH', {}), source_field)
            value = style_row[field]
            if value is not None and (small is None or large is None or not math.isclose(
                    value, small - large, abs_tol=1e-8, rel_tol=1e-10)):
                style_row[field] = None
                style['gaps'].append(f'{field}: unconfirmed by both effective index returns')
    describe(style, [style_row] if style_row else [], STYLE, None, len(styles))
    style['row'] = style_row
    style['acquired_at_basis'] = ('Latest source acquisition among the two index inputs and ALL_A breadth '
                                  'used by the style partition. The derived partition has no separate timestamp.')
    times = [fetched_at(by_code.get(code, {}).get('fetched_at_bjt')) for code in ('000852.SH', '000300.SH')]
    times.append(fetched_at(breadth['acquired_at_bjt']))
    if style_row and all(times):
        style['acquired_at_bjt'] = max(times).isoformat()
    elif style_row:
        style['gaps'].append('Incomplete source acquisition times for the derived partition.')

    drilldown, raw = {}, {}
    sector_names = {}
    for module, (time_field, fields) in DRILLDOWN.items():
        block, rows = section_source(state, baseline, read, module, day)
        if module == 'margin_financing' and rows and 'margin_coverage_ok' in rows[0]:
            describe_margin(state, block, rows, legacy=not research)
        else:
            describe(block, rows, fields, time_field, len(rows))
        if module == 'sector_rotation':
            sector_names = {r['wind_code']: r.get('industry_name') for r in rows if r.get('level') == 1}
        if module == 'etf_flow':
            flags = [r['nav_source_confirmed'] for r in rows if r.get('nav_source_confirmed') is not None]
            block['coverage']['nav_source_confirmed_rows'] = sum(v is True for v in flags) if flags else None
        drilldown[module] = block
        raw[module] = rows
    # Keep older evidence explicitly dated and separate from today's values and counts.
    blocks = {'index_daily': indices, 'market_breadth': breadth,
              'analysis/style_relative_performance': style, **drilldown}
    fields_by_module = {'index_daily': ('fetched_at_bjt', INDEX),
                        'market_breadth': ('latest_fetch_bjt', BREADTH),
                        'analysis/style_relative_performance': (None, STYLE), **DRILLDOWN}
    for module, block in blocks.items():
        if block['coverage']['selected_rows'] and block['status'] in ('complete', 'baseline'):
            continue
        if module == 'margin_financing' and 'latest_complete_date' in block:
            prior = previous_margin(state, baseline, read, day, legacy=not research)
            if prior:
                block['previous_available'] = prior
                block['latest_complete_date'] = prior['source_date']
            continue
        days = {d for (m, d) in baseline if m == module and d < day}
        days.update(d for d, e in state['modules'].get(module, {}).items() if d < day and e.get('path'))
        if days:
            prior, rows = section_source(state, baseline, read, module, max(days))
            selected = [r for r in rows if r['scope'] == 'ALL_A'] if module == 'market_breadth' else rows
            time_field, fields = fields_by_module[module]
            describe(prior, selected, fields, time_field, len(rows))
            if time_field is None:
                prior['acquired_at_basis'] = 'No independent acquisition timestamp in this earlier derived partition.'
            block['previous_available'] = prior
    screen = {'schema_version': SCHEMA_VERSION, 'as_of_trade_date': day, 'units': UNITS,
              'indices': indices, 'breadth': breadth, 'style': style, 'drilldown': drilldown}
    if stock_files is not None:
        sessions = {d for (module, d) in baseline if module in ('index_daily', 'stock_daily')}
        sessions.update(state.get('calendar', []))
        for module in ('index_daily', 'stock_daily'):
            sessions.update(d for d, e in state['modules'].get(module, {}).items() if e.get('path'))
        sessions.add(day)
        window = sorted(d for d in sessions if d <= day)[-6:]

        def load_stock(d, fields):
            return section_source(state, baseline, read, 'stock_daily', d, fields)

        stock_files.update(stock_outputs(day, window, load_stock, breadth['row'], sector_names, fetched_at))
        screen['stock_screen'] = file_ref(STOCK_PATH, stock_files[STOCK_PATH])
        if research:
            cross = {d for m, d in baseline if m == 'cross_asset' and d < day}
            cross.update(d for d, e in state['modules'].get('cross_asset', {}).items()
                         if d < day and e.get('path'))

            def load(module, d, columns=None):
                return section_source(state, baseline, read, module, d, columns, acquisition=True)

            screen['research_context'] = research_context(
                day, sessions, [*sorted(cross)[-4:], day], load, fetched_at, by_code, groups, drilldown, raw,
                reference=cross_units(baseline, read) if extended else None)
    return json_bytes(screen)
