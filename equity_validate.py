"""Audit the worktree or verify the content selected for publication."""
from contextlib import suppress
from datetime import date
from hashlib import sha256
import json
import re
from tempfile import NamedTemporaryFile
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from equity_store import BASE, digest, read_json


def active_partitions(store, state=None, *, worktree=True):
    state = store.state if state is None else state
    if (state.get('version') != 1 or state.get('base_cutoff') != store.cutoff
            or (worktree and store.state_file.resolve() != store.live.resolve()/'manifest.json')):
        raise ValueError('Invalid incremental manifest')
    for module, days in state['modules'].items():
        for day, row in days.items():
            if not row.get('path'):
                continue
            signature = row['sha256']
            expected = f'{module}/trade_date={day}/part-{signature[:20]}.parquet'
            if (module not in store.meta['modules'] or date.fromisoformat(day).isoformat() != day
                    or re.fullmatch(r'[0-9a-f]{64}', signature) is None or row['path'] != expected
                    or (worktree and (store.live/expected).resolve() != store.live.resolve()/expected)):
                raise ValueError(f'Invalid incremental partition path: {module} {day}')
            yield 'data/'+expected, day, row


def verify_partition(raw, path, day, row):
    if sha256(raw).hexdigest() != row['sha256']:
        raise ValueError(f'Incorrect partition SHA-256: {path}')
    table = pq.ParquetFile(pa.BufferReader(raw), page_checksum_verification=True).read()
    keys = table.select(row['keys']).to_pandas()
    observed = {c: len(table)-table[c].null_count for c in table.column_names}
    axis = 'a_date' if 'a_date' in table.column_names else 'date'
    source_dates = pc.unique(table[axis]).to_pylist() if axis in table.column_names else []
    if (len(table) != row['rows'] or not len(table) or not row['keys'] or keys.isna().any().any()
            or keys.duplicated().any() or row.get('observed', observed) != observed
            or any(str(value) != day for value in source_dates)):
        raise ValueError(f'Invalid keys, source date, row count or coverage: {path}')
    if 'margin_coverage' in row:
        check = row['margin_coverage']
        guarded = ('mrg_long_bal','net_financing_1d_cny','net_financing_5d_cny','net_financing_20d_cny',
                   'net_financing_return_corr_20d','balance_increase_on_index_decline',
                   'financing_buy_minus_repay','top5_financing_share_pct','top10_financing_share_pct',
                   'top20_financing_share_pct')
        groups = {r['scope']: r for r in table.to_pylist()}
        main = groups.get('ALL_A', {})
        total = groups.get('EDB_M0075992', {}).get('margin_combined_cny')
        if (check['ok'] != bool(main.get('margin_coverage_ok'))
                or check['observed'] != main.get('mrg_long_bal_observed', 0)
                or check['edb'] != bool(total and total > 0)
                or (row['status'] == 'complete' and not (check['ok'] and check['edb']))):
            raise ValueError(f'Inconsistent margin disclosure: {path}')
        for scope, group in groups.items():
            if scope != 'EDB_M0075992' and not group.get('margin_coverage_ok'):
                if any(group.get(key) is not None for key in guarded):
                    raise ValueError(f'Incomplete margin sample used for {scope}: {path}')


def validate_inventory(meta):
    for key in ('inventory', 'field_coverage'):
        item = meta[key]
        if digest(BASE/item['file']) != item['sha256']:
            raise ValueError(item['file'])


def validate(store, full=False):
    validate_inventory(store.meta)
    inventory = pq.ParquetFile(BASE/store.meta['inventory']['file'])
    baseline_count = inventory.metadata.num_rows
    if full:
        for row in inventory.read().to_pylist():
            path = BASE/row['path']
            if digest(path) != row['sha256'] or pq.ParquetFile(path).metadata.num_rows != row['rows']:
                raise ValueError(str(path))
    partitions = list(active_partitions(store))
    for name, day, row in partitions:
        path = store.live/row['path']
        verify_partition(path.read_bytes(), name, day, row)
    print('Verified', baseline_count, 'baseline inventory records;',
          len(partitions), 'active incremental partitions', flush=True)


class PublicationValidation:
    """Reuse a proof only for the same immutable Git blob and manifest assertions."""
    def __init__(self, live, timing):
        self.path = live/'_local'/'partition_verification.json'
        self.timing = timing
        self.baseline_proof = None
        self.artifact_trees = set()
        try:
            cache = read_json(self.path, {})
        except (OSError, ValueError):
            cache = {}
        proofs = cache.get('proofs') if isinstance(cache, dict) and cache.get('version') == 1 else None
        self.proofs = proofs if isinstance(proofs, dict) else {}

    def verify(self, store, partitions, blobs, read):
        with self.timing.stage('publication_validation') as event:
            baseline = tuple((store.meta[key]['file'], store.meta[key]['sha256'])
                             for key in ('inventory','field_coverage'))
            if baseline != self.baseline_proof:
                validate_inventory(store.meta)
                self.baseline_proof = baseline
            current = {}
            checked = 0
            for path, day, row in partitions:
                blob = blobs.get(path)
                if not blob:
                    raise FileNotFoundError(path)
                proof = [blob, row['sha256'], row['rows'], row['keys'], row.get('observed')]
                if 'margin_coverage' in row:
                    proof.extend([row['margin_coverage'], row['status']])
                if self.proofs.get(path) != proof:
                    raw = read(path)
                    if raw is None:
                        raise FileNotFoundError(path)
                    verify_partition(raw, path, day, row)
                    checked += 1
                current[path] = proof
            event.update(checked=checked, reused=len(current)-checked, active=len(current))
            print(f'发布校验：完整回读 {checked} 个分区，复用 {len(current)-checked} 个已验证分区。', flush=True)
            if current != self.proofs:
                self.proofs = current
                self.save()

    def save(self):
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.path.parent,
                                    suffix='.part', delete=False) as stream:
                temporary = Path(stream.name)
                json.dump({'version': 1, 'proofs': self.proofs}, stream, separators=(',', ':'))
            temporary.replace(self.path)
        except OSError:
            # Evidence is an optimization. The verified candidate remains publishable.
            pass
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)
