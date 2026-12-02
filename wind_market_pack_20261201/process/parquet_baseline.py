"""Verified Parquet baseline for the one-off Wind export. All operations are offline."""
import csv
import datetime as dt
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from fetch_wind_market_pack import END, START, records
import market_build as market

ROOT = market.ROOT
BASE = ROOT / 'parquet'
CATALOG = BASE / 'manifest.json'
BOOLS = {'explicit_end_date', 'official_document', 'authoritative_media', 'market_rumor'}
STRING_IDS = {'month', 'wind_news_id', 'option_code', 'us_code', 'code', 'scope', 'board', 'ranks_id'}
STOCK_KEYS = ['date', 'wind_code']


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def json_output(path, data):
    temp = path.with_suffix('.json.part')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)


def standard_type(name, kind):
    if name in ('date', 'a_date'):
        return pa.date32()
    if name in ('timestamp_bjt', 'fetched_at_bjt', 'latest_fetch_bjt', 'directory_fetched_at_bjt'):
        return pa.timestamp('us', tz='Asia/Shanghai')
    if pa.types.is_null(kind):
        return pa.bool_() if name in BOOLS or name.startswith('in_') else pa.string()
    if pa.types.is_large_string(kind):
        return pa.string()
    return kind


def standard_table(table):
    schema = pa.schema([(f.name, standard_type(f.name, f.type)) for f in table.schema])
    return table.cast(schema)


def csv_table(path):
    with path.open(encoding='utf-8-sig', newline='') as handle:
        names = next(csv.reader(handle))
    ids = {c:'string[pyarrow]' for c in names
           if c in STRING_IDS or c.endswith(('_code', '_request_id', '_id'))}
    frame = pd.read_csv(path, low_memory=False, dtype_backend='pyarrow', dtype=ids,
                        float_precision='round_trip', keep_default_na=False, na_values=[''])
    result = standard_table(pa.Table.from_pandas(frame, preserve_index=False))
    if len(result) == 0:
        fields = [(c, pa.bool_() if c in BOOLS else standard_type(c, pa.string())) for c in names]
        return pa.schema(fields).empty_table()
    return result


def write_verified(path, table):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.part')
    pq.write_table(table, temp, compression='zstd', compression_level=3, version='2.6',
                   write_statistics=True, write_page_checksum=True)
    observed = pq.ParquetFile(temp, page_checksum_verification=True).read()
    if not observed.equals(table, check_metadata=False):
        raise ValueError(f'Parquet round-trip differs: {path}')
    temp.replace(path)
    return sha(path)


def day_value(label):
    return dt.date.fromisoformat(str(label)[:10]) if label is not None else None


def by_date(table, axis):
    if not len(table):
        return []
    labels = np.array([day_value(v) for v in table[axis].to_pylist()])
    if any(v is None for v in labels):
        raise ValueError(f'missing partition coordinate: {axis}')
    order = np.argsort(labels, kind='stable')
    if not np.array_equal(order, np.arange(len(order))):
        table = table.take(pa.array(order))
        labels = labels[order]
    starts = np.r_[0, 1 + np.flatnonzero(labels[1:] != labels[:-1]), len(labels)]
    return [(labels[i], table.slice(int(i), int(j-i))) for i, j in zip(starts[:-1], starts[1:])]


class Writer:
    def __init__(self):
        self.parts = []
        self.coverage = []
        self.modules = {}
        self.pool = ThreadPoolExecutor(max_workers=5)

    def module(self, name, path, schema, work, *, category, source, axis=None,
               keys=(), expected=None, export=None, notes=None):
        folder = BASE / path
        folder.mkdir(parents=True, exist_ok=True)
        metadata = folder / '_common_metadata'
        tmp = folder / '_common_metadata.part'
        pq.write_metadata(schema, tmp)
        tmp.replace(metadata)
        partition_key = ('published_date' if axis in ('published_at_bjt', 'published_date') else 'trade_date') if axis else None

        def partition(item):
            day, source_table = item
            table = source_table() if callable(source_table) else source_table
            if not table.schema.equals(schema, check_metadata=False):
                raise ValueError(f'inconsistent schema: {name} {day}')
            if day and partition_key == 'trade_date' and not START <= str(day) <= END:
                raise ValueError(f'outside requested dates: {name} {day}')
            if day:
                dest = folder / (partition_key + '=' + day.isoformat()) / 'part-00000.parquet'
            else:
                dest = folder / ('empty.parquet' if axis else 'part-00000.parquet')
            fingerprint = write_verified(dest, table)
            item = dict(module=name, source_date=day, rows=len(table),
                        path=dest.relative_to(BASE).as_posix(), bytes=dest.stat().st_size, sha256=fingerprint)
            nonnull = [len(table)-table[c].null_count for c in table.column_names]
            return item, nonnull

        partitions = list(self.pool.map(partition, work))
        if not partitions:
            partitions = [partition((None, schema.empty_table()))]
        total = sum(r['rows'] for r, _ in partitions)
        if expected is not None and total != expected:
            raise ValueError(f'{name}: {total} rows vs {expected} expected')
        days = sorted(r['source_date'] for r, _ in partitions if r['source_date'])
        for row, _ in partitions:
            self.parts.append(row)
        dates = [r['source_date'] for r, _ in partitions]
        sizes = [r['rows'] for r, _ in partitions]
        columns = schema.names
        width = len(columns)
        self.coverage.append(pa.table({
            'module': pa.array([name] * (len(dates)*width)).dictionary_encode(),
            'source_date': pa.array([d for d in dates for _ in columns], type=pa.date32()),
            'field': pa.array(columns*len(dates)).dictionary_encode(),
            'rows': pa.array(np.repeat(sizes, width), type=pa.int64()),
            'observed': pa.array([n for _, cells in partitions for n in cells], type=pa.int64())
        }))
        metadata_item = dict(path=path, category=category, source=source, export=export,
                             partition_key=partition_key, source_date_column=axis, primary_key=list(keys),
                             rows=total, partitions=len(days), first_date=str(days[0]) if days else None,
                             last_date=str(days[-1]) if days else None, schema_sha256=sha(metadata),
                             fields={f.name:str(f.type) for f in schema})
        if notes:
            metadata_item['notes'] = notes
        self.modules[name] = metadata_item
        print('Parquet', name, total, 'rows,', len(days), 'dated partitions', flush=True)

    def csv(self, path, name, folder, category, origin, axis=None, keys=(), expected=None, notes=None):
        table = csv_table(path)
        if keys and len(table):
            keyframe = table.select(keys).to_pandas()
            if keyframe.isna().any().any() or keyframe.duplicated().any():
                raise ValueError(f'invalid primary key in {name}')
        work = by_date(table, axis) if axis else [(None, table)]
        self.module(name, folder, table.schema, work, category=category, source=origin, axis=axis,
                    keys=keys, expected=expected, export=path.relative_to(ROOT).as_posix(), notes=notes)


def stock_daily(writer):
    files = {}
    for dirname in ('history_equity_days', 'equity_days'):
        for path in (ROOT/'process'/dirname).glob('*.parquet'):
            if START <= path.stem <= END:
                if path.stem in files:
                    raise ValueError(f'overlapping source stock partitions: {path.stem}')
                files[path.stem] = path
    counts = pd.read_csv(ROOT/'02_market_breadth.csv', usecols=['scope','date','member_count'])
    expected = counts[counts.scope.eq('ALL_A')].set_index('date').member_count.to_dict()
    if set(expected) != set(files):
        raise ValueError('Stock source dates differ from the audited all-A breadth dates.')
    schemas = [pq.read_schema(p).remove_metadata() for p in files.values()]
    unified = pa.unify_schemas(schemas, promote_options='permissive')
    schema = pa.schema([(f.name, standard_type(f.name, f.type)) for f in unified])

    def load(path):
        table = pq.ParquetFile(path).read()
        if (len(table) != expected[path.stem] or table['wind_code'].null_count or
                pc.count_distinct(table['wind_code']).as_py() != len(table)):
            raise ValueError(f'Stock primary key / breadth denominator: {path.stem}')
        if set(pc.unique(table['date']).to_pylist()) != {path.stem}:
            raise ValueError(f'Stock source date: {path.stem}')
        arrays = []
        for field in schema:
            if field.name in table.column_names:
                value = table[field.name].cast(field.type)
            elif field.name == 'quote_method' and path.parent.name == 'equity_days':
                value = pa.repeat(pa.scalar('WSS', field.type), len(table))
            else:
                value = pa.nulls(len(table), type=field.type)
            arrays.append(value)
        return pa.Table.from_arrays(arrays, schema=schema)

    work = [(day_value(day), lambda p=p:load(p)) for day, p in sorted(files.items())]
    writer.module('stock_daily', 'stock_daily', schema, work, category='raw_security_detail',
                  source='process/equity_days and process/history_equity_days', axis='date',
                  keys=STOCK_KEYS, expected=sum(expected.values()),
                  notes='逐股Wind日行情、两融及可取得的当日分类。各日名单数量与02表ALL_A一致。各列保留原始请求键；无报价或无权限的字段为空。')


def snapshots(writer):
    market.ENTRIES = market.raw_entries()
    snapshots = {}
    eligible = set(market.INDICES) | {'000510.SH'}
    for raw in market.source('wset', lambda a:a[0] in ('indexconstituent','sectorconstituent')):
        args = dict(v.split('=',1) for v in raw['args'][1].split(';') if '=' in v)
        day, scope = args.get('date',''), args.get('windcode')
        if args.get('sectorid') == market.SID_A:
            scope = 'ALL_A'
        if not START <= day <= END or (scope != 'ALL_A' and scope not in eligible):
            continue
        for row in records(raw):
            code = row.get('wind_code')
            if not code:
                continue
            key = day, scope, code
            item = dict(date=day, scope=scope, wind_code=code, name=row.get('sec_name'),
                        request_id=raw['id'], fetched_at_bjt=raw['finished'])
            if key not in snapshots or snapshots[key]['fetched_at_bjt'] < raw['finished']:
                snapshots[key] = item
    table = standard_table(pa.Table.from_pylist(list(snapshots.values())))
    writer.module('membership_snapshots','membership_snapshots',table.schema,by_date(table,'date'),
                  category='raw_security_detail', source='Wind WSET exact-date member directories',
                  axis='date', keys=['date','scope','wind_code'], expected=len(snapshots))

    from sector_history import dated_classifications
    snapshots = []
    stamps = {r['id']:r['finished'] for r in market.ENTRIES}
    for level, dated in dated_classifications().items():
        for day, frame in dated.items():
            if START <= day <= END:
                f = frame.rename_axis('wind_code').reset_index().copy()
                f['level'], f['date'] = level, day
                f['fetched_at_bjt'] = f.request_id.map(stamps)
                snapshots.append(f)
    frame = pd.concat(snapshots, ignore_index=True)
    keys = ['date','wind_code','level']
    if frame.duplicated(keys).any():
        raise ValueError('Duplicate historical sector classification')
    table = standard_table(pa.Table.from_pandas(frame, preserve_index=False))
    writer.module('sector_classification_snapshots','sector_classification_snapshots',table.schema,
                  by_date(table,'date'), category='raw_security_detail',
                  source='Wind WSS indexcode_sw historical classification checks', axis='date', keys=keys)


def build():
    BASE.mkdir(exist_ok=True)
    manifest_path = ROOT/'manifest.json'
    pack = json.loads(manifest_path.read_text(encoding='utf-8'))
    writer = Writer()
    try:
        for item in pack['tables']:
            path = ROOT/item['file']
            if sha(path) != item['sha256']:
                raise ValueError('Unaudited primary CSV: '+path.name)
            name = path.stem.split('_',1)[1]
            axis = 'published_at_bjt' if name == 'policy_news' else 'date'
            writer.csv(path,name,name,'primary','validated Wind export',axis,item['key'],item['rows'])
        stock_daily(writer)
        snapshots(writer)
        for fname, meta in sorted(pack['analysis_files'].items()):
            path = ROOT/'analysis'/fname
            if sha(path) != meta['sha256']:
                raise ValueError('Unaudited analysis CSV: '+fname)
            with path.open(encoding='utf-8-sig',newline='') as stream:
                cols = next(csv.reader(stream))
            axis = next((c for c in ('a_date','date','published_at_bjt','published_date') if c in cols),None)
            family = 'analysis' if axis else 'reference'
            origin = 'public source documents' if path.stem.startswith('policy_') else 'validated analysis export'
            writer.csv(path, family+'/'+path.stem, family+'/'+path.stem, family, origin, axis)
        writer.csv(ROOT/'data_dictionary.csv','reference/data_dictionary','reference/data_dictionary','reference','validated field dictionary')
        for name, items in [('stock_listing',market.info('equity_universe.json')['listing_fields'])]:
            table = standard_table(pa.Table.from_pylist(items))
            writer.module('reference/'+name,'reference/'+name,table.schema,[(None,table)],
                          category='reference',source='Wind security identity / listing and termination fields')
    finally:
        writer.pool.shutdown()
    index_schema = pa.schema([('module',pa.string()),('source_date',pa.date32()),('rows',pa.int64()),
                              ('path',pa.string()),('bytes',pa.int64()),('sha256',pa.string())])
    inventory = pa.Table.from_pylist(writer.parts,schema=index_schema)
    index_hash = write_verified(BASE/'partitions.parquet',inventory)
    coverage_hash = write_verified(BASE/'field_coverage.parquet',pa.concat_tables(writer.coverage).unify_dictionaries())
    counts = dict(modules=len(writer.modules), primary_rows=sum(t['rows'] for t in pack['tables']),
                  source_stock_rows=writer.modules['stock_daily']['rows'],
                  partition_files=len(writer.parts), dated_partitions=sum(v['partitions'] for v in writer.modules.values()),
                  total_rows=sum(v['rows'] for v in writer.modules.values()),
                  bytes=sum(r['bytes'] for r in writer.parts))
    meta = dict(format_version=1,cutoff=END,timezone='Asia/Shanghai',primary_storage='Parquet / ZSTD',
                latest_wind_receipt_bjt=pack['last_api_call'],verified='All published Parquet data round-tripped with original values, nulls, schema and row counts.',
                counts=counts,inventory={'file':'partitions.parquet','sha256':index_hash},
                field_coverage={'file':'field_coverage.parquet','sha256':coverage_hash}, modules=writer.modules)
    json_output(CATALOG, meta)
    pack['parquet_baseline'] = dict(path='parquet',manifest='parquet/manifest.json',sha256=sha(CATALOG),
                                   counts=counts,daily_runner_status='independent_manual_entry',owner='farfromexact/China-Equity-Engine')
    pack['future_manual_data_go']['baseline_path']='parquet'
    pack['future_manual_data_go']['sha256']=sha(ROOT/'process/data_go_handoff.md')
    report = ROOT/'quality_report.md'
    tag = '\n## Parquet 历史基线\n'
    current = report.read_text(encoding='utf-8').split(tag)[0].rstrip()
    stock = writer.modules['stock_daily']
    report.write_text(current+'\n'+tag+'\n'+
                      f"主存储位于 [parquet](parquet/README.md)。13张主表共 {counts['primary_rows']:,} 行；"
                      f"另有 {stock['rows']:,} 个逐股交易日，覆盖 {stock['first_date']} 至 {stock['last_date']} 的 {stock['partitions']} 个交易日。"
                      f"主表、逐股明细、历史名单、分析和参考资料共 {counts['modules']} 个数据集。"
                      f"逐分区回读与源表比较了所有列、所有行和空值。逐模块范围见 [基线清单](parquet/manifest.json)。"
                      "A 股专用仓库已提供独立的手动增量入口。\n",encoding='utf-8')
    for path in (report, ROOT/'fetch_wind_market_pack.py', ROOT/'process/parquet_baseline.py', ROOT/'process/data_go_handoff.md', BASE/'README.md'):
        pack['support_files'][path.relative_to(ROOT).as_posix()]={'bytes':path.stat().st_size,'sha256':sha(path)}
    json_output(manifest_path,pack)
    print('BASELINE',json.dumps(counts),flush=True)


def export_csv(destination):
    """Render analysis and primary CSV exports from the verified baseline, without Wind."""
    meta = json.loads(CATALOG.read_text(encoding='utf-8'))
    inventory = pq.read_table(BASE/meta['inventory']['file']).to_pylist()
    rows = {}
    for item in inventory:
        rows.setdefault(item['module'],[]).append(item)
    for name, module in meta['modules'].items():
        if not module['export']:
            continue
        path = destination/module['export']
        path.parent.mkdir(parents=True,exist_ok=True)
        with path.open('w',encoding='utf-8-sig',newline='') as stream:
            for i, part in enumerate(rows[name]):
                source = BASE/part['path']
                if sha(source) != part['sha256']:
                    raise ValueError('Partition checksum mismatch: '+part['path'])
                frame = pq.ParquetFile(source).read().to_pandas(types_mapper=pd.ArrowDtype)
                for col in frame:
                    if isinstance(frame[col].dtype,pd.ArrowDtype) and pa.types.is_timestamp(frame[col].dtype.pyarrow_dtype):
                        frame[col]=frame[col].map(lambda s:s.isoformat() if pd.notna(s) else None)
                frame.to_csv(stream,index=False,header=(i==0),float_format='%.12g')
    print('CSV exports:',destination,flush=True)
