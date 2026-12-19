"""Publish a verified data snapshot to origin/main, preserving other local work."""
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
import json
import os
import subprocess

import pyarrow as pa
import pyarrow.parquet as pq

from equity_store import Store, publication_lock
from equity_screen import RADAR_MANIFEST_PATH, SCREEN_PATH, SOURCE_MANIFEST, outputs_for, verified_bytes
from equity_stock_screen import STOCK_OUTPUTS
from equity_validate import active_partitions, verify_partition


MAIN = 'refs/heads/main'
UPSTREAM = 'refs/remotes/origin/main'
PENDING = 'refs/data-go/pending'
START = b'<!-- data-go-status -->'
END = b'<!-- /data-go-status -->'


class GitError(RuntimeError):
    pass


def git(root, *args, content=None, index=None, auto_maintenance=True):
    env = os.environ.copy()
    if index is not None:
        env['GIT_INDEX_FILE'] = str(index)
    config = [] if auto_maintenance else ['-c', 'maintenance.auto=false', '-c', 'gc.auto=0']
    cmd = ['git', *config, *args]
    result = subprocess.run(cmd, cwd=root, env=env, input=content, capture_output=True)
    if result.returncode:
        message = (result.stderr or result.stdout).decode('utf-8', errors='replace').strip()
        raise GitError(f'git {args[0]} ({result.returncode}): {message}')
    return result.stdout


def oid(root, ref):
    return git(root, 'rev-parse', '--verify', ref).decode('ascii').strip()


@contextmanager
def tree_reader(root, tree):
    """Read candidate blobs through one Git process."""
    with subprocess.Popen(['git', 'cat-file', '--batch'], cwd=root, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as process:
        def read(path):
            if '\n' in path or '\r' in path:
                raise ValueError(f'Invalid Git blob path: {path!r}')
            process.stdin.write(f'{tree}:{path}\n'.encode('utf-8'))
            process.stdin.flush()
            header = process.stdout.readline().split()
            if header and header[-1] == b'missing':
                return None
            if len(header) != 3 or header[1] != b'blob':
                raise GitError(f'无法读取候选提交中的 {path}')
            size = int(header[2])
            raw = process.stdout.read(size)
            if len(raw) != size or process.stdout.read(1) != b'\n':
                raise GitError(f'候选提交中的 {path} 读取不完整')
            return raw
        yield read


def data_blobs(root, tree):
    entries = git(root, 'ls-tree', '-r', '-z', tree, '--', 'data').split(b'\0')
    blobs = {}
    for entry in filter(None, entries):
        meta, path = entry.split(b'\t', 1)
        mode, kind, blob = meta.split()
        if mode in (b'100644', b'100755') and kind == b'blob':
            blobs[path.decode('utf-8')] = blob.decode('ascii')
    return blobs


def check_main(root):
    if git(root, 'branch', '--show-current').strip() != b'main':
        raise GitError('增量发布的目标是 origin/main，请从本仓库 main 工作区运行。')
    merge_head = git(root, 'rev-parse', '--git-path', 'MERGE_HEAD').decode().strip()
    if (root/merge_head).exists() or git(root, 'ls-files', '--unmerged'):
        raise GitError('工作区有待解决的 Git 合并冲突。')


def sync_main(root, validation, *, auto_maintenance=True):
    """Reuse upstream work and recognize only our own unpushed data commits."""
    check_main(root)
    git(root, 'fetch', '--no-tags', 'origin', f'{MAIN}:{UPSTREAM}', auto_maintenance=auto_maintenance)
    head, upstream = oid(root, 'HEAD'), oid(root, UPSTREAM)
    if git(root, 'ls-tree', upstream, '--', 'data/manifest.json'):
        state = json.loads(git(root,'show',upstream+':data/manifest.json'))
        info = readme_status(state).decode().splitlines()[0].replace('**','')
    else:
        info = '远端已有历史基线，暂无增量清单。'
    print(f'远端 origin/main {upstream[:12]}。{info}',flush=True)
    if head == upstream:
        return
    base = git(root, 'merge-base', head, upstream).decode('ascii').strip()
    # A previous process may have finished writing its verified files before committing.
    manifest = root/'data'/'manifest.json'
    if (base == head and manifest.is_file()
            and git(root,'diff','--name-only',head,upstream,'--','data/manifest.json')):
        before = git(root,'ls-tree',head,'--','data/manifest.json').split()
        current = git(root,'hash-object','--path=data/manifest.json',str(manifest)).strip()
        if not before or before[2] != current:
            store = Store(manifest.parent)
            with publication_lock(store.live/'_local'):
                store.reload()
                head = commit_snapshot(root, store, validation)
    if base == head:
        git(root, 'merge', '--ff-only', upstream, auto_maintenance=False)
        return
    if git(root, 'for-each-ref', '--format=%(objectname)', PENDING).strip() != head.encode():
        raise GitError('本地 main 含有本流程之外的未发布提交，需先核对这些提交。')
    if base != upstream:
        tree = merged_snapshot_tree(root, base, head, upstream, validation)
        merged = git(root, 'commit-tree', tree, '-p', head, '-p', upstream,
                     '-m', 'Merge upstream updates into the verified data snapshot').decode().strip()
        git(root, 'merge', '--ff-only', merged, auto_maintenance=False)
        git(root, 'update-ref', PENDING, merged, head)


def readme_status(state):
    modules = state['modules']
    rows = [row for days in modules.values() for row in days.values()]
    active = sum(bool(row.get('path')) for row in rows)
    dates = [day for day,row in modules.get('index_daily', {}).items() if row.get('path')]
    asof = max([state['base_cutoff'], *dates])
    counts = [sum(row.get('status') == flag for row in rows)
              for flag in ('partial', 'deferred', 'unavailable')]
    lines = [f'指数日线最近交易日 **{asof}**。增量清单含 **{active}** 个有效分区。'
             f'按模块和源日期计，部分取得 {counts[0]} 项，待披露或待收盘 {counts[1]} 项，'
             f'无权限或不可用 {counts[2]} 项。']
    margins = modules.get('margin_financing', {})
    check = margins.get(asof, {}).get('margin_coverage', {})
    if check.get('exchanges'):
        pairs = check['exchanges']
        matched = '、'.join(f"{label} {pairs[m]['matched']}/{pairs[m]['expected']}"
                           for m, label in [('SH','沪市'),('SZ','深市'),('BJ','北交所')])
        latest = max((day for day, row in margins.items() if day <= asof and row.get('status') == 'complete'
                      and row.get('margin_coverage', {}).get('ok') and row['margin_coverage'].get('edb')),
                     default='暂无')
        lines.extend(['', f"**两融**　最近完整日期 {latest}。{asof} 融资余额匹配上期样本 {matched}。"
                      f"市场两融总额{'已取得' if check['edb'] else '待披露'}。"
                      + ('' if check['ok'] else '全 A 覆盖不足，相关总量和变动留空。')])

    futures = {day: row for day, row in modules.get('futures_daily', {}).items() if row.get('path')}
    if any(row.get('settlement_check') for row in futures.values()):
        revised = sum(row.get('observed', {}).get('settle_original', 0) for row in futures.values())
        pending = sum(len(row.get('settlement_check', {}).get('pending', [])) for row in futures.values())
        latest = max(futures)
        note = f'**期指结算**　增量日线中已修订 {revised} 条，仍有 {pending} 条跨日冲突待确认。'
        if futures[latest].get('settlement_check', {}).get('status') == 'awaiting_next_session':
            note += f'{latest} 等待下一交易日的前结算价核对。'
        lines.extend(['', note])

    tables = (
        (('个股市值', 'stock_daily', 'mkt_cap_ard'),
         ('涨跌停标记', 'stock_daily', 'maxupordown'),
         ('行业涨跌幅', 'sector_rotation', 'pct_chg'),
         ('行业成交额', 'sector_rotation', 'amt'),
         ('行业换手率', 'sector_rotation', 'turn')),
        (('期权 IV', 'options_surface', 'iv_pct'),
         ('Gamma', 'options_surface', 'gamma'),
         ('ATM IV', 'analysis/option_expiries', 'atm_iv_pct'),
         ('期指结算', 'futures_daily', 'settle'),
         ('5 分持仓', 'futures_intraday_5m', 'position'),
         ('30 分持仓', 'futures_intraday_30m', 'position')),
    )

    def coverage(day, module, field):
        entry = modules.get(module, {}).get(day, {})
        total = entry.get('rows')
        if not entry.get('path') or not total:
            return '—'
        observed = entry.get('observed') or {}
        count = observed.get(field)
        if count is None:
            count = '—'
        cell = f'{count}/{total}'
        if field == 'position' and observed.get('oi'):
            cell += f"（oi {observed['oi']}/{total}）"
        return cell

    field_days = {day for table in tables for _, module, _ in table
                  for day, entry in modules.get(module, {}).items() if entry.get('path')}
    sessions = set(state.get('calendar', [])) | set(dates) | field_days
    recent = sorted(sessions, reverse=True)[:20]
    if field_days.intersection(recent):
        lines.extend(['', '<details>', '<summary>最近 20 个交易日的增量字段覆盖</summary>', '',
                      '各列为字段非空行数 / 当日对应分区总行数。ATM IV 按标的和到期日分组。'
                      '期指分钟持仓取 position，旧字段 oi 单独列示。— 表示无增量分区或清单未登记计数。'])
        for table in tables:
            records = []
            for day in recent:
                cells = [coverage(day, module, field) for _, module, field in table]
                if any(cell != '—' for cell in cells):
                    records.append(f'| {day} | ' + ' | '.join(cells) + ' |')
            if not records:
                continue
            lines.extend(['', '| 交易日 | ' + ' | '.join(title for title, _, _ in table) + ' |',
                          '| --- |' + ' ---: |' * len(table), *records])
        lines.extend(['', '</details>'])

    pending = {}
    unavailable = []
    for module, entries in sorted(modules.items()):
        blocked = 0
        for day, entry in entries.items():
            status = entry.get('status')
            if status in ('partial', 'deferred'):
                pending.setdefault(day, {}).setdefault(status, []).append(module)
            elif status == 'unavailable':
                blocked += 1
        if blocked:
            unavailable.append(f'{module}（{blocked} 个源日期）')
    if pending:
        lines.extend(['', '<details>', '<summary>各源日期待补模块</summary>', '',
                      '| 源日期 | 部分取得 | 待披露或待收盘 |', '| --- | --- | --- |'])
        for day, statuses in sorted(pending.items(), reverse=True):
            partial = '、'.join(statuses.get('partial', [])) or '—'
            deferred = '、'.join(statuses.get('deferred', [])) or '—'
            lines.append(f'| {day} | {partial} | {deferred} |')
        lines.extend(['', '</details>'])
    if unavailable:
        lines.extend(['', '无权限或不可用的模块包括 ' + '、'.join(unavailable) + '。'])
    return '\n'.join(lines).encode('utf-8')


def render_readme(original, status):
    before, start, rest = original.partition(START)
    old, end, after = rest.partition(END)
    if not start or not end:
        raise ValueError('README.md 缺少完整的 data-go-status 区段。')
    newline = b'\r\n' if b'\r\n' in old else b'\n'
    status = status.replace(b'\r\n', b'\n').replace(b'\n', newline)
    return before + start + newline*2 + status + newline*2 + end + after


def index_file(root, path, data, index=None):
    blob = git(root, 'hash-object', '-w', '--stdin', content=data).decode().strip()
    git(root, 'update-index', '--add', '--cacheinfo', f'100644,{blob},{path}', index=index)


def stage_screen(root, index, state, read, validation):
    with validation.timing.stage('radar_validation'):
        outputs = outputs_for(state, read)
        for path, raw in outputs.items():
            index_file(root, path, raw, index)
    return outputs


def materialize_generated(root, outputs):
    for name, payload in outputs.items():
        path = root/name
        if path.is_file() and path.read_bytes() == payload:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, suffix='.part', delete=False) as tmp:
            temp = Path(tmp.name)
            tmp.write(payload)
        try:
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def three_way(base, local, remote, label):
    if local == remote or remote == base:
        return local
    if local == base:
        return remote
    raise GitError(f'两端都修改了 {label}，已保留本地提交，请核对更正。')


def observed_values(root, ref, row):
    blob = git(root, 'show', f"{ref}:data/{row['path']}")
    table = pq.ParquetFile(pa.BufferReader(blob)).read()
    # Quotes measured at different market times must remain distinct.
    cols = sorted(c for c in table.column_names if 'request_id' not in c and
                  'fetched_at' not in c and c != 'latest_fetch_bjt')
    return table.select(cols).sort_by([(key, 'ascending') for key in row['keys']])


def merge_entry(root, base, local, remote, head, upstream, label):
    if local and remote and local != base and remote != base:
        a = {k:v for k,v in local.items() if k != 'checked_window_bjt'}
        b = {k:v for k,v in remote.items() if k != 'checked_window_bjt'}
        if a == b:
            window = max(local.get('checked_window_bjt',''), remote.get('checked_window_bjt',''))
            return dict(b, checked_window_bjt=window) if window else b
        if local.get('path') and not remote.get('path'):
            return local
        if remote.get('path') and not local.get('path'):
            return remote
        if (local.get('path') and remote.get('path') and local['status'] == remote['status']
                and local['keys'] == remote['keys'] and local['rows'] == remote['rows']
                and observed_values(root, head, local).equals(observed_values(root, upstream, remote))):
            return remote
    return three_way(base, local, remote, label)


def merged_margin_dates(state, parents):
    """A new date on terminal B may depend on an older correction from A."""
    def digest(snapshot, module, day):
        return snapshot.get('modules', {}).get(module, {}).get(day, {}).get('sha256')

    modules = state['modules']
    dates = sorted(set(state.get('calendar', [])) | set(modules.get('margin_financing', {})))
    for i, day in enumerate(dates):
        entry = modules.get('margin_financing', {}).get(day, {})
        if not entry.get('margin_coverage'):
            continue
        window = dates[max(0, i-20):i+1]
        def matches(parent):
            if digest(parent, 'margin_financing', day) != entry.get('sha256'):
                return False
            return all(digest(parent, mod, d) == digest(state, mod, d)
                       for d in window for mod in ('stock_daily','index_daily'))
        if not any(matches(parent) for parent in parents):
            yield day


def stage_merged_margins(root, index, folder, state, parents, read):
    """Use the merged Git blobs as the only source for incremental inputs."""
    from equity_features import rebuild_margins
    dates = list(merged_margin_dates(state, parents))
    if not dates:
        return
    class MergedStore(Store):
        def frame(self, module, day, columns=None):
            entry = self.status(module, day)
            if entry.get('path'):
                path = self.live/entry['path']
                if not path.resolve().is_relative_to(self.live):
                    raise GitError('Invalid merged margin source path')
                if not path.is_file():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(verified_bytes(read, 'data/'+entry['path'],entry['sha256']))
            return super().frame(module, day, columns)

    store = MergedStore(folder/'data')
    store.state = state
    store.save()
    # Materialize only the immutable partitions needed by the affected windows.
    with store.batch():
        for day in dates:
            prior = store.status('margin_financing',day)
            rebuild_margins(store,day,checked_window=prior.get('checked_window_bjt'))
            row = store.status('margin_financing',day)
            name = 'data/'+row['path']
            raw = (store.live/row['path']).read_bytes()
            verify_partition(raw,name,day,row)
            index_file(root,name,raw,index)
    state['modules']['margin_financing'] = store.state['modules']['margin_financing']


def merged_snapshot_tree(root, base, head, upstream, validation):
    # Resolve raw entries before rebuilding the generated files from the combined tree.
    result = subprocess.run(['git','merge-tree','--write-tree','--name-only','--no-messages',
                             '-z',head,upstream], cwd=root, capture_output=True)
    tree, *conflicts = result.stdout.rstrip(b'\0').split(b'\0')
    generated = {name.encode() for name in ('README.md', SOURCE_MANIFEST, SCREEN_PATH, RADAR_MANIFEST_PATH, *STOCK_OUTPUTS)}
    unexpected = set(conflicts) - generated - {b''}
    if result.returncode not in (0,1) or unexpected or not tree:
        raise GitError('远端合并有文件需要核对：' +
                       (b', '.join(sorted(unexpected)) or result.stderr).decode(errors='replace'))
    versions = (base, head, upstream)
    states = [json.loads(git(root, 'show', ver+':data/manifest.json'))
              if git(root, 'ls-tree', ver, '--', 'data/manifest.json') else {} for ver in versions]
    managed = {'calendar', 'calendar_checked_through', 'modules', 'artifacts'}
    state = three_way(*[{k:v for k,v in s.items() if k not in managed} for s in states],
                      '增量清单格式').copy()
    if not state:  # None of the commits has a data manifest.
        if conflicts and result.returncode:
            raise GitError('README 修改需要核对。')
        return tree.decode()
    artifact_keys = set().union(*(s.get('artifacts', {}) for s in states))
    for key in sorted(artifact_keys - {'equity_screen'}):
        entry = three_way(*(s.get('artifacts', {}).get(key) for s in states), f'artifacts/{key}')
        if entry is not None:
            state.setdefault('artifacts', {})[key] = entry
    state['calendar'] = sorted({d for s in states for d in s.get('calendar',[])})
    through = max(s.get('calendar_checked_through','') for s in states)
    if through:
        state['calendar_checked_through'] = through
    state['modules'] = {}
    for module in sorted({m for s in states for m in s.get('modules',{})}):
        entries = [s.get('modules',{}).get(module,{}) for s in states]
        for day in sorted(set().union(*entries)):
            row = merge_entry(root, *(v.get(day) for v in entries), head, upstream, f'{module}/{day}')
            if row is not None:
                state['modules'].setdefault(module,{})[day] = row
    docs = [render_readme(git(root, 'show', ver+':README.md'), b'') for ver in versions]
    with TemporaryDirectory() as temp:
        folder = Path(temp).resolve()
        for name,doc in zip(('base','local','remote'),docs):
            (folder/name).write_bytes(doc)
        doc = git(root, 'merge-file', '-p', str(folder/'local'), str(folder/'base'), str(folder/'remote'))
        index = folder/'index'
        candidate = tree.decode()
        git(root, 'read-tree', candidate, index=index)
        if state['modules'].get('margin_financing'):
            with tree_reader(root, candidate) as read:
                stage_merged_margins(root, index, folder, state, states[1:], read)
            candidate = git(root, 'write-tree', index=index).decode().strip()
        with tree_reader(root, candidate) as read:
            stage_screen(root, index, state, read, validation)
        index_file(root,'README.md',render_readme(doc,readme_status(state)),index)
        merged = git(root, 'write-tree', index=index).decode().strip()
        validation.artifact_trees.add(merged)
        return merged


def commit_snapshot(root, store, validation, upstream=None):
    """Build the manifest, Radar summary and README status against the same source tree."""
    head = oid(root, 'HEAD')
    tracked = data_blobs(root, head)
    saved = json.loads(git(root, 'cat-file', 'blob', tracked[SOURCE_MANIFEST])) if SOURCE_MANIFEST in tracked else None
    if saved is not None and not store.state_file.is_file():
        raise FileNotFoundError(store.state_file)
    edited = set(git(root, 'diff', '--name-only', '--no-renames', '-z', head, '--', 'data').decode('utf-8').split('\0'))
    referenced = {'data/' + row['path'] for days in store.state['modules'].values()
                  for row in days.values() if row.get('path')}
    if edited & referenced:
        raise ValueError('已发布分区在本地被修改：' + ', '.join(sorted(edited & referenced)))
    saved_manifest = store.state == saved if store.state_file.is_file() else saved is None
    radar_paths = {SCREEN_PATH, RADAR_MANIFEST_PATH, *STOCK_OUTPUTS}
    managed_edit = bool(edited & radar_paths)
    if saved_manifest and not managed_edit and head == upstream:
        print('本地数据与已同步的远端一致，无待发布批次。', flush=True)
        return head

    partitions = list(active_partitions(store))
    head_tree = oid(root, head+'^{tree}')
    if saved_manifest and not managed_edit and radar_paths <= tracked.keys():
        with tree_reader(root, head_tree) as read:
            validation.verify(store, partitions, tracked, read)
            if head_tree not in validation.artifact_trees:
                with validation.timing.stage('radar_validation'):
                    # Pending retries verify the exact historical bytes. New snapshots
                    # and merges always use the current extension in stage_screen.
                    context = json.loads(read(SCREEN_PATH)).get('research_context')
                    outputs = outputs_for(store.state, read, research=context is not None,
                                          extended='units_version' in (context or {}))
                    if any(outputs[name] != read(name) for name in radar_paths):
                        raise ValueError('待发布提交的 Radar 与有效原件不一致。')
                    if json.loads(outputs[SOURCE_MANIFEST]) != store.state:
                        raise ValueError('待发布提交的 Radar 登记不一致。')
                validation.artifact_trees.add(head_tree)
        return head

    paths = sorted(referenced - tracked.keys())
    for path in paths:
        if not (root/path).is_file():
            raise FileNotFoundError(root/path)
    specs = b''.join(path.encode('utf-8') + b'\0' for path in paths)
    status = readme_status(store.state)
    readme = git(root, 'show', head + ':README.md')
    published_readme = render_readme(readme, status)

    with TemporaryDirectory() as temp:
        index = Path(temp).resolve()/'index'
        git(root, 'read-tree', head, index=index)
        if specs:
            git(root, 'add', '--force', '--pathspec-from-file=-', '--pathspec-file-nul', content=specs, index=index)
        candidate = git(root, 'write-tree', index=index).decode().strip()
        with tree_reader(root, candidate) as read:
            validation.verify(store, partitions, data_blobs(root, candidate), read)
            outputs = stage_screen(root, index, store.state, read, validation) if store.state_file.exists() else {}
        index_file(root, 'README.md', published_readme, index)
        tree = git(root, 'write-tree', index=index).decode().strip()
        validation.artifact_trees.add(tree)
    materialize_generated(root, outputs)
    if tree == head_tree:
        return head

    date_label = max(store.dates('index_daily'), default=store.cutoff)
    title = f'Publish verified A-share data through {date_label}'
    commit = git(root, 'commit-tree', tree, '-p', head, '-m', title).decode().strip()
    # Advance both refs together. A failed push can retry this exact commit.
    changes = f'update {MAIN} {commit} {head}\nupdate {PENDING} {commit}\n'
    git(root, 'update-ref', '-m', title, '--stdin', content=changes.encode())
    restore = specs + b''.join(name.encode() + b'\0' for name in outputs)
    if restore:
        git(root, 'restore', '--staged', '--source=' + commit, '--pathspec-from-file=-',
            '--pathspec-file-nul', content=restore)
    if published_readme != readme:
        # Preserve separate edits in the user's index and working copy, including a deletion.
        if git(root, 'ls-files', '--stage', '--', 'README.md').strip():
            staged = git(root, 'show', ':README.md')
            if START in staged and END in staged:
                index_file(root, 'README.md', render_readme(staged, status))
        path = root/'README.md'
        if path.exists():
            working = path.read_bytes()
            if START in working and END in working:
                path.write_bytes(render_readme(working, status))
    return commit


def publish(root, store, validation):
    """Validate a coherent snapshot, push without force, then verify the remote ref."""
    for attempt in range(2):
        with validation.timing.stage('prepare_publication'):
            with publication_lock(store.live/'_local'):
                store.reload()
                upstream = oid(root, UPSTREAM)
                commit = commit_snapshot(root, store, validation, upstream)
        if commit == upstream:
            return
        try:
            with validation.timing.stage('git_push'):
                git(root, 'push', 'origin', f'{commit}:{MAIN}')
        except GitError:
            if attempt:
                raise
            with validation.timing.stage('sync_retry'):
                sync_main(root, validation, auto_maintenance=False)
            store = Store(store.live)
            continue
        with validation.timing.stage('remote_readback'):
            tip = git(root, 'ls-remote', '--exit-code', 'origin', MAIN).split()[0].decode()
        if tip != commit:
            with validation.timing.stage('sync_after_push'):
                sync_main(root, validation, auto_maintenance=False)
            git(root, 'merge-base', '--is-ancestor', commit, UPSTREAM)
            tip = oid(root, UPSTREAM)
        print(f'已核验远端 origin/main，数据提交 {commit}，远端最新提交 {tip}', flush=True)
        return
