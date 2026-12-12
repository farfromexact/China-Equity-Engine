"""Read the verified initial snapshot and atomically publish daily Parquet overlays."""
from contextlib import contextmanager
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import tempfile

import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from equity_minutes import FUTURES_MINUTES, check_positions, normalize_positions

ROOT = Path(__file__).resolve().parent
PACK = ROOT/'wind_market_pack_20261201'
BASE = PACK/'parquet'
SKIP = {'policy_news':'Wind WND history requires entitlement'}


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()


def read_json(path, default):
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else default


def normalized(table):
    frame = table.to_pandas()
    for field in table.schema:
        if pa.types.is_date(field.type):
            frame[field.name] = frame[field.name].map(lambda v:v.isoformat() if pd.notna(v) else None)
        elif pa.types.is_timestamp(field.type):
            frame[field.name] = frame[field.name].map(lambda v:v.isoformat() if pd.notna(v) else None)
    return frame


@contextmanager
def publication_lock(folder):
    """Only serialize the manifest handoff. Wind sessions and other repositories are independent."""
    folder.mkdir(parents=True,exist_ok=True)
    with (folder/'publication.lock').open('a+b') as lock:
        if os.name == 'nt':
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(),msvcrt.LK_LOCK,1)
        else:
            import fcntl
            fcntl.flock(lock,fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == 'nt':
                lock.seek(0)
                msvcrt.locking(lock.fileno(),msvcrt.LK_UNLCK,1)
            else:
                fcntl.flock(lock,fcntl.LOCK_UN)


class Store:
    def __init__(self, live=None):
        self.live = Path(live) if live else ROOT/'data'
        self.state_file = self.live/'manifest.json'
        self.meta = read_json(BASE/'manifest.json',{})
        if not self.meta:
            raise RuntimeError('Missing baseline parquet/manifest.json')
        self.cutoff = self.meta['cutoff']
        items = pq.ParquetFile(BASE/'partitions.parquet').read(columns=['module','source_date','path']).to_pylist()
        self.base = {(r['module'],str(r['source_date'])):BASE/r['path'] for r in items if r['source_date']}
        self.reload()

    def reload(self):
        if getattr(self, '_batch', False):
            return
        self.state = read_json(self.state_file,{'version':1,'base_cutoff':self.cutoff,'modules':{},'calendar':[]})

    def save(self):
        if getattr(self, '_batch', False):
            return
        self.live.mkdir(parents=True,exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w',dir=self.live,delete=False,suffix='.part',encoding='utf-8') as out:
            json.dump(self.state,out,indent=2,ensure_ascii=False)
            tmp = Path(out.name)
        tmp.replace(self.state_file)

    @contextmanager
    def batch(self):
        """Point readers to repaired sources and their derived partitions together."""
        original = self.state_file.read_bytes() if self.state_file.exists() else None
        self.reload()
        self._batch = True
        try:
            yield
            with publication_lock(self.live/'_local'):
                current = self.state_file.read_bytes() if self.state_file.exists() else None
                if current != original:
                    raise ValueError('Incremental manifest changed during collection')
                self._batch = False
                self.save()
        finally:
            self._batch = False
            self.reload()

    def calendar(self, days=()):
        if days:
            with publication_lock(self.live/'_local'):
                self.reload()
                self.state['calendar'] = sorted(set(self.state['calendar'])|set(days))
                self.save()
        return sorted(set(self.state['calendar'])|set(self.dates('index_daily')))

    def status(self,module,day):
        return self.state['modules'].get(module,{}).get(day,{})

    def path(self,module,day):
        active = self.status(module,day).get('path')
        return self.live/active if active else self.base.get((module,day))

    def dates(self,module):
        base = {day for name,day in self.base if name==module}
        active = {day for day,row in self.state['modules'].get(module,{}).items() if row.get('path')}
        return sorted(base|active)

    def frame(self,module,day,columns=None):
        path = self.path(module,day)
        if not path:
            return pd.DataFrame(columns=columns)
        file = pq.ParquetFile(path)
        selected = [c for c in columns if c in file.schema_arrow.names] if columns else None
        if module in FUTURES_MINUTES and columns and ('position' in columns or 'oi' in columns):
            selected.extend(c for c in ('position', 'oi') if c in file.schema_arrow.names and c not in selected)
        frame = normalized(file.read(columns=selected))
        if module in FUTURES_MINUTES:
            frame = normalize_positions(frame)
            if columns and 'oi' in columns and 'position' in frame:
                frame['oi'] = frame['position']
        return frame.reindex(columns=columns) if columns else frame

    def history(self,module,day,n,columns=None):
        dates = [v for v in self.dates(module) if v<day][-n:]
        parts = [self.frame(module,v,columns) for v in dates]
        return pd.concat(parts,ignore_index=True) if parts else pd.DataFrame(columns=columns)

    def mark(self,module,day,status,reason='',*,checked_window=None):
        with publication_lock(self.live/'_local'):
            self.reload()
            slot=self.state['modules'].setdefault(module,{}).setdefault(day,{})
            slot.update(status=status,reason=reason)
            if checked_window is not None:
                slot['checked_window_bjt']=checked_window
            else:
                slot.pop('checked_window_bjt', None)
            self.save()

    def put(self,module,day,frame,keys,*,status='complete',reason='',replace_rows=False,checked_window=None,
            expected_entry=None,margin_coverage=None):
        if frame.empty:
            self.mark(module,day,status,reason,checked_window=checked_window)
            return 0
        frame=frame.copy()
        if frame[keys].isna().any().any() or frame.duplicated(keys).any():
            raise ValueError(f'Invalid primary key in {module} {day}')
        axis='a_date' if 'a_date' in frame else ('date' if 'date' in frame else None)
        if axis and not frame[axis].astype(str).eq(day).all():
            raise ValueError(f'Wrong source date in {module} {day}')
        with publication_lock(self.live/'_local'):
            self.reload()
            if expected_entry is not None and self.status(module,day) != expected_entry:
                raise ValueError(f'Partition changed during repair: {module} {day}')
            old=self.frame(module,day)
            if module in FUTURES_MINUTES:
                frame = normalize_positions(frame)
                if 'position' in frame and 'position' in old:
                    check_positions(frame.set_index(keys)['position'], old.set_index(keys)['position'],
                                    f'{module} {day}')
            if len(old) and not replace_rows:
                # Patch only observed cells. Corrections retain the rest of each already verified row.
                frame=frame.set_index(keys).combine_first(old.set_index(keys)).reset_index()
            frame=frame.sort_values(keys,kind='stable').reset_index(drop=True)
            for field in ('date','a_date'):
                if field in frame:frame[field]=pd.to_datetime(frame[field],format='%Y-%m-%d').dt.date
            table=pa.Table.from_pandas(frame,preserve_index=False).replace_schema_metadata(None)
            original=self.meta['modules'].get(module)
            if original:
                schema=pq.read_schema(BASE/original['path']/'_common_metadata')
                cols=[]
                for f in schema:
                    if f.name not in table.column_names:
                        cols.append(pa.nulls(len(table),type=f.type))
                    else:
                        col=table[f.name]
                        if pa.types.is_timestamp(f.type) and not pa.types.is_timestamp(col.type):
                            col=pa.array(pd.to_datetime(frame[f.name],utc=True,errors='raise'),type=f.type,from_pandas=True)
                        else:
                            col=pc.cast(col,f.type)
                        cols.append(col)
                extra=[f for f in table.schema if f.name not in schema.names]
                table=pa.Table.from_arrays(cols+[table[f.name] for f in extra],schema=pa.schema([*schema,*extra]))
            dest=self.live/module/('trade_date='+day)
            dest.mkdir(parents=True,exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=dest,delete=False,suffix='.part') as tmp:
                staging=Path(tmp.name)
            try:
                pq.write_table(table,staging,compression='zstd',write_page_checksum=True)
                if not pq.ParquetFile(staging,page_checksum_verification=True).read().equals(table):
                    raise ValueError('Parquet verification failed')
                signature=digest(staging)
                target=dest/('part-'+signature[:20]+'.parquet')
                staging.replace(target)
                self.state['modules'].setdefault(module,{})[day]=dict(path=target.relative_to(self.live).as_posix(),
                    rows=len(table),sha256=signature,status=status,reason=reason,keys=keys,
                    observed={c:len(table)-table[c].null_count for c in table.column_names})
                if checked_window is not None:
                    self.state['modules'][module][day]['checked_window_bjt']=checked_window
                if margin_coverage is not None:
                    self.state['modules'][module][day]['margin_coverage']=margin_coverage
                self.save()
            finally:
                staging.unlink(missing_ok=True)
        return len(table)
