"""Publish a verified data snapshot to origin/main, preserving other local work."""
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
import json
import os
import subprocess

import pyarrow as pa
import pyarrow.parquet as pq

from equity_store import Store, publication_lock
from equity_screen import RADAR_MANIFEST_PATH, SCREEN_PATH, SOURCE_MANIFEST, outputs_for
from equity_stock_screen import STOCK_OUTPUTS


MAIN = 'refs/heads/main'
UPSTREAM = 'refs/remotes/origin/main'
PENDING = 'refs/data-go/pending'
START = b'<!-- data-go-status -->'
END = b'<!-- /data-go-status -->'


class GitError(RuntimeError):
    pass


def git(root, *args, content=None, index=None):
    env = os.environ.copy()
    if index is not None:
        env['GIT_INDEX_FILE'] = str(index)
    cmd = ['git', *args]
    result = subprocess.run(cmd, cwd=root, env=env, input=content, capture_output=True)
    if result.returncode:
        message = (result.stderr or result.stdout).decode('utf-8', errors='replace').strip()
        raise GitError(f'git {args[0]} ({result.returncode}): {message}')
    return result.stdout


def oid(root, ref):
    return git(root, 'rev-parse', '--verify', ref).decode('ascii').strip()


def check_main(root):
    if git(root, 'branch', '--show-current').strip() != b'main':
        raise GitError('增量发布的目标是 origin/main，请从本仓库 main 工作区运行。')
    merge_head = git(root, 'rev-parse', '--git-path', 'MERGE_HEAD').decode().strip()
    if (root/merge_head).exists() or git(root, 'ls-files', '--unmerged'):
        raise GitError('工作区有待解决的 Git 合并冲突。')


def sync_main(root, validate=None):
    """Reuse upstream work and recognize only our own unpushed data commits."""
    check_main(root)
    git(root, 'fetch', '--no-tags', 'origin', f'{MAIN}:{UPSTREAM}')
    head, upstream = oid(root, 'HEAD'), oid(root, UPSTREAM)
    if git(root, 'ls-tree', upstream, '--', 'data/manifest.json'):
        state = json.loads(git(root,'show',upstream+':data/manifest.json'))
        info = readme_status(state).decode().replace('**','')
    else:
        info = '远端已有历史基线，暂无增量清单。'
    print(f'远端 origin/main {upstream[:12]}。{info}',flush=True)
    if head == upstream:
        return
    base = git(root, 'merge-base', head, upstream).decode('ascii').strip()
    # A previous process may have finished writing its verified files before committing.
    manifest = root/'data'/'manifest.json'
    if (base == head and validate is not None and manifest.is_file()
            and git(root,'diff','--name-only',head,upstream,'--','data/manifest.json')):
        before = git(root,'ls-tree',head,'--','data/manifest.json').split()
        current = git(root,'hash-object','--path=data/manifest.json',str(manifest)).strip()
        if not before or before[2] != current:
            store = Store(manifest.parent)
            with publication_lock(store.live/'_local'):
                store.reload()
                validate(store)
                head = commit_snapshot(root,store)
    if base == head:
        git(root, 'merge', '--ff-only', upstream)
        return
    if git(root, 'for-each-ref', '--format=%(objectname)', PENDING).strip() != head.encode():
        raise GitError('本地 main 含有本流程之外的未发布提交，需先核对这些提交。')
    if base != upstream:
        tree = merged_snapshot_tree(root, base, head, upstream)
        merged = git(root, 'commit-tree', tree, '-p', head, '-p', upstream,
                     '-m', 'Merge upstream updates into the verified data snapshot').decode().strip()
        git(root, 'merge', '--ff-only', merged)
        git(root, 'update-ref', PENDING, merged, head)


def readme_status(state):
    rows = [row for days in state['modules'].values() for row in days.values()]
    active = sum(bool(row.get('path')) for row in rows)
    dates = [day for day,row in state['modules'].get('index_daily', {}).items() if row.get('path')]
    asof = max([state['base_cutoff'], *dates])
    counts = [sum(row.get('status') == flag for row in rows)
              for flag in ('partial', 'deferred', 'unavailable')]
    return (f'指数日线最近交易日 **{asof}**。增量清单含 **{active}** 个有效分区。'
            f'按模块和源日期计，部分取得 {counts[0]} 项，待披露或待收盘 {counts[1]} 项，'
            f'无权限或不可用 {counts[2]} 项。').encode('utf-8')


def render_readme(original, status):
    before, start, rest = original.partition(START)
    old, end, after = rest.partition(END)
    if not start or not end:
        raise ValueError('README.md 缺少完整的 data-go-status 区段。')
    newline = b'\r\n' if b'\r\n' in old else b'\n'
    return before + start + newline*2 + status + newline*2 + end + after


def index_file(root, path, data, index=None):
    blob = git(root, 'hash-object', '-w', '--stdin', content=data).decode().strip()
    git(root, 'update-index', '--add', '--cacheinfo', f'100644,{blob},{path}', index=index)


def stage_screen(root, index, state):
    """Resolve immutable inputs from the candidate Git tree, including a three-way merge."""
    tree = git(root, 'write-tree', index=index).decode().strip()

    def read(path):
        if git(root, 'ls-tree', tree, '--', path):
            return git(root, 'cat-file', 'blob', f'{tree}:{path}')
        return None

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


def merged_snapshot_tree(root, base, head, upstream):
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
        git(root, 'read-tree', tree.decode(), index=index)
        stage_screen(root, index, state)
        index_file(root,'README.md',render_readme(doc,readme_status(state)),index)
        return git(root, 'write-tree', index=index).decode().strip()


def commit_snapshot(root, store):
    """Build the manifest, Radar summary and README status against the same source tree."""
    head = oid(root, 'HEAD')
    tracked = set(git(root, 'ls-tree', '-r', '--name-only', '-z', head, '--', 'data').split(b'\0'))
    paths = {('data/' + row['path']).encode('utf-8')
             for days in store.state['modules'].values() for row in days.values() if row.get('path')}
    paths -= tracked  # Previously published content-addressed data is immutable.
    if store.state_file.exists():
        paths.add(b'data/manifest.json')
    specs = b''.join(path + b'\0' for path in sorted(paths))
    status = readme_status(store.state)
    readme = git(root, 'show', head + ':README.md')
    published_readme = render_readme(readme, status)

    with TemporaryDirectory() as temp:
        index = Path(temp).resolve()/'index'
        git(root, 'read-tree', head, index=index)
        if specs:
            git(root, 'add', '--force', '--pathspec-from-file=-', '--pathspec-file-nul', content=specs, index=index)
        outputs = stage_screen(root, index, store.state) if store.state_file.exists() else {}
        index_file(root, 'README.md', published_readme, index)
        tree = git(root, 'write-tree', index=index).decode().strip()
    materialize_generated(root, outputs)
    if tree == oid(root, head + '^{tree}'):
        return head

    date_label = max(store.dates('index_daily'), default=store.cutoff)
    title = f'Publish verified A-share data through {date_label}'
    commit = git(root, 'commit-tree', tree, '-p', head, '-m', title).decode().strip()
    # Advance both refs together. A failed push can retry this exact commit.
    changes = f'update {MAIN} {commit} {head}\nupdate {PENDING} {commit}\n'
    git(root, 'update-ref', '-m', title, '--stdin', content=changes.encode())
    restore = specs + b''.join(name.encode() + b'\0' for name in outputs if name != SOURCE_MANIFEST)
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


def publish(root, store, validate):
    """Validate a coherent snapshot, push without force, then verify the remote ref."""
    for attempt in range(2):
        with publication_lock(store.live/'_local'):
            store.reload()
            validate(store)
            commit = commit_snapshot(root, store)
        try:
            if commit != oid(root, UPSTREAM):
                git(root, 'push', 'origin', f'{commit}:{MAIN}')
        except GitError:
            if attempt:
                raise
            sync_main(root,validate)
            store = Store(store.live)
            continue
        tip = git(root, 'ls-remote', '--exit-code', 'origin', MAIN).split()[0].decode()
        if tip != commit:
            sync_main(root,validate)
            git(root, 'merge-base', '--is-ancestor', commit, UPSTREAM)
        print(f'已核验远端 origin/main，数据提交 {commit}，远端最新提交 {tip}', flush=True)
        return
