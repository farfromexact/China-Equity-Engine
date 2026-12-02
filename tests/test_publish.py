"""Exercise the manual CLI against a local bare remote without a Wind session."""
import hashlib
import json
from pathlib import Path
from datetime import datetime
import sys
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

import data
from equity_publish import END, MAIN, START, git, oid
from equity_store import Store


class Publish(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = folder/'checkout'
        self.remote = folder/'origin.git'
        self.root.mkdir()
        self.remote.mkdir()
        git(self.remote, 'init', '--bare', '--initial-branch=main')
        git(self.root, 'init', '--initial-branch=main')
        self.identity(self.root)
        self.initial_readme = b'# Project\n\n' + START + b'\n\nInitial\n\n' + END + b'\n'
        (self.root/'README.md').write_bytes(self.initial_readme)
        git(self.root, 'add', 'README.md')
        git(self.root, 'commit', '-m', 'Baseline')
        git(self.root, 'remote', 'add', 'origin', str(self.remote))
        git(self.root, 'push', '-u', 'origin', 'main')
        self.store = Store(self.root/'data')
        day = '2026-12-02'
        frame = pd.DataFrame([dict(date=day, wind_code='000300.SH', close=100.0)])
        self.store.put('index_daily', day, frame, ['date','wind_code'])
        self.store.mark('etf_flow', day, 'deferred', 'waiting for dated NAV')

    def identity(self, root):
        git(root, 'config', 'user.name', 'Test')
        git(root, 'config', 'user.email', 'test@example.invalid')

    def cli(self, *args, root=None):
        root = root or self.root
        with patch.object(data, 'ROOT', root), \
             patch.object(data, 'Store', side_effect=lambda: Store(root/'data')), \
             patch.object(data, 'datetime', wraps=datetime) as clock, \
             patch.object(data, 'Wind', side_effect=AssertionError('unexpected Wind call')), \
             patch.object(sys, 'argv', ['data.py', *args]):
            clock.now.return_value = datetime(2026,12,2,17,tzinfo=data.TZ)
            return data.main()

    def test_second_terminal_uses_new_remote_data_before_planning(self):
        other = self.root.parent/'second-terminal'
        git(self.root.parent, 'clone', str(self.remote), str(other))
        self.identity(other)
        day = '2026-12-02'
        self.store.mark('etf_flow',day,'deferred','waiting for dated NAV',
                        checked_window=day+'/after_close')
        self.store.mark('policy_news',day,'unavailable','no WND authority')
        self.assertEqual(self.cli('publish'),0)
        first = oid(self.remote,MAIN)
        self.assertEqual(self.cli('go','--date',day,'--modules','index_daily,etf_flow,policy_news',
                                  root=other),0)
        self.assertEqual(oid(other,'HEAD'),first)
        self.assertEqual(oid(self.remote,MAIN),first)
        synced = Store(other/'data')
        self.assertEqual(synced.frame('index_daily',day).close.item(),100.0)
        selected = ['index_daily','etf_flow','policy_news']
        later = data.plan(synced,[day],day,selected,day,window='2026-12-03/before_close')
        self.assertEqual(later,{day:{'etf_flow':'deferred'}})
        explicit = data.plan(synced,[day],day,selected,day,window=day+'/after_close',retry_pending=True)
        self.assertEqual(set(explicit[day]),{'etf_flow','policy_news'})

    def test_go_publishes_only_verified_files_and_readme_status(self):
        readme = self.root/'README.md'
        readme.write_bytes(self.initial_readme + b'Unpublished staged text\n')
        staged = self.root/'other.txt'
        staged.write_text('unrelated staged content', encoding='utf-8')
        git(self.root, 'add', 'README.md', 'other.txt')
        readme.write_bytes(readme.read_bytes() + b'Unpublished working text\n')
        (self.store.live/'raw.csv').write_text('local export', encoding='utf-8')
        (self.store.live/'old.parquet').write_bytes(b'unreferenced')

        args = ('go', '--through', self.store.cutoff, '--modules', 'index_daily')
        self.assertEqual(self.cli(*args), 0)
        first = oid(self.remote, MAIN)
        self.assertEqual(first, oid(self.root, 'HEAD'))
        manifest = json.loads(git(self.remote, 'show', 'main:data/manifest.json'))
        row = manifest['modules']['index_daily']['2026-12-02']
        path = 'data/' + row['path']
        files = git(self.remote, 'ls-tree', '-r', '--name-only', 'main').decode().splitlines()
        self.assertEqual(set(files), {'README.md','data/manifest.json',path})
        self.assertEqual(hashlib.sha256(git(self.remote, 'show', 'main:'+path)).hexdigest(), row['sha256'])
        public_readme = git(self.remote, 'show', 'main:README.md')
        self.assertIn(b'2026-12-02', public_readme)
        self.assertNotIn(b'Unpublished', public_readme)
        self.assertIn(b'Unpublished staged text', git(self.root, 'show', ':README.md'))
        self.assertNotIn(b'Unpublished working text', git(self.root, 'show', ':README.md'))
        self.assertIn(b'Unpublished working text', readme.read_bytes())
        self.assertIn(b'other.txt', git(self.root, 'diff', '--cached', '--name-only'))
        self.assertEqual(self.cli(*args), 0)
        self.assertEqual(oid(self.remote, MAIN), first)

    def test_retry_reuses_local_commit_and_preserves_an_upstream_update(self):
        previous = oid(self.remote, MAIN)
        git(self.root, 'remote', 'set-url', '--push', 'origin', str(self.root.parent/'missing.git'))
        self.assertEqual(self.cli('publish'), 1)
        pending = oid(self.root, 'HEAD')
        self.assertNotEqual(previous, pending)
        self.assertEqual(oid(self.remote, MAIN), previous)

        other = self.root.parent/'other'
        git(self.root.parent, 'clone', str(self.remote), str(other))
        self.identity(other)
        (other/'notes.md').write_text('Upstream research notes\n', encoding='utf-8')
        git(other, 'add', 'notes.md')
        git(other, 'commit', '-m', 'Update research notes')
        git(other, 'push', 'origin', 'main')
        remote_store = Store(other/'data')
        contracts = pd.DataFrame([dict(date='2026-12-02',wind_code='IF2612.CFE',close=4000.0)])
        remote_store.put('futures_daily','2026-12-02',contracts,['date','wind_code'])
        self.assertEqual(self.cli('publish',root=other),0)
        git(self.root, 'remote', 'set-url', '--push', 'origin', str(self.remote))
        self.assertEqual(self.cli('publish'), 0)
        git(self.remote, 'merge-base', '--is-ancestor', pending, MAIN)
        self.assertEqual(git(self.remote, 'show', 'main:notes.md'), b'Upstream research notes\n')
        snapshot = json.loads(git(self.remote,'show','main:data/manifest.json'))['modules']
        self.assertTrue({'index_daily','futures_daily','etf_flow'}.issubset(snapshot))
        self.assertEqual(oid(self.root, 'HEAD'), oid(self.remote, MAIN))

    def test_failed_validation_leaves_remote_unchanged(self):
        previous = oid(self.remote, MAIN)
        self.store.path('index_daily','2026-12-02').unlink()
        with self.assertRaises(FileNotFoundError):
            self.cli('publish')
        self.assertEqual(oid(self.remote, MAIN), previous)


if __name__ == '__main__':
    unittest.main()
