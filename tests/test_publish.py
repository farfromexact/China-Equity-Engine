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
from equity_screen import RADAR_MANIFEST_PATH, SCREEN_PATH, SOURCE_MANIFEST
from equity_stock_screen import STOCK_OUTPUTS, STOCK_PATH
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

    def read_radar(self, ref):
        raw = git(self.remote, 'show', f'{ref}:{SCREEN_PATH}')
        screen = json.loads(raw)
        small = json.loads(git(self.remote, 'show', f'{ref}:{RADAR_MANIFEST_PATH}'))
        native = json.loads(git(self.remote, 'show', f'{ref}:{SOURCE_MANIFEST}'))
        digest = hashlib.sha256(raw).hexdigest()
        self.assertEqual(small, dict(schema_version=1, domain='equity', trade_date=screen['as_of_trade_date'],
                                     as_of=None, screen=dict(path=SCREEN_PATH, bytes=len(raw), sha256=digest),
                                     source_manifest=SOURCE_MANIFEST))
        self.assertEqual(native['artifacts']['equity_screen'], dict(path=SCREEN_PATH, sha256=digest, schema_version=1))
        stock_raw = git(self.remote, 'show', f'{ref}:{STOCK_PATH}')
        self.assertEqual(hashlib.sha256(stock_raw).hexdigest(), screen['stock_screen']['sha256'])
        stock = json.loads(stock_raw)
        self.assertEqual(stock['trade_date'], screen['as_of_trade_date'])
        for part in stock['row_parts']:
            raw = git(self.remote, 'show', ref + ':' + part['path'])
            self.assertEqual((len(raw), hashlib.sha256(raw).hexdigest()), (part['bytes'], part['sha256']))
        for block in [screen['indices'], screen['breadth'], screen['style'], *screen['drilldown'].values()]:
            for entry in [block, block.get('previous_available', {})]:
                source = entry.get('source')
                if source:
                    self.assertEqual(hashlib.sha256(git(self.remote, 'show', ref+':'+source['path'])).hexdigest(),
                                     source['sha256'])
        return screen

    def cli(self, *args, root=None, wind=None):
        root = root or self.root
        wind = wind or AssertionError('unexpected Wind call')
        with patch.object(data, 'ROOT', root), \
             patch.object(data, 'Store', side_effect=lambda: Store(root/'data')), \
             patch.object(data, 'datetime', wraps=datetime) as clock, \
             patch.object(data, 'Wind', side_effect=wind), \
             patch.object(sys, 'argv', ['data.py', *args]):
            clock.now.return_value = datetime(2026,12,2,17,tzinfo=data.TZ)
            return data.main()

    def timing(self, root=None):
        log = (root or self.root)/'data'/'_local'/'timings.jsonl'
        return json.loads(log.read_text(encoding='utf-8').splitlines()[-1])

    def test_go_measures_mock_collection_through_verified_publication(self):
        day = '2026-12-02'
        self.store.mark('index_daily', day, 'partial', 'missing index quotes')

        def make_wind(timing):
            class SimulatedWind:
                def call(self, method, code, fields, start, end, options):
                    with timing.sdk_call(method):
                        assert method == 'wsd' and start == end == day
                        names = fields.split(',')
                        return dict(error=0, codes=[code], fields=names, times=[day],
                                    data=[[100] for field in names], id=code,
                                    finished=day+'T17:01:00+08:00')
            return SimulatedWind()

        self.assertEqual(self.cli('go', '--date', day, '--modules', 'index_daily', wind=make_wind), 0)
        timing = self.timing()
        stages = {row['stage'] for row in timing['stages']}
        self.assertTrue({'sync','wind_connect','module','derived','collection','publication_validation',
                         'radar_validation','git_push','remote_readback'} <= stages)
        self.assertEqual(timing['wind']['wsd']['sdk_calls'], 7)
        snapshot = self.read_radar(oid(self.remote, MAIN))
        self.assertEqual(len(snapshot['indices']['rows']), 7)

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
        with patch('equity_publish.git', wraps=git) as commands:
            self.assertEqual(self.cli('go','--date',day,'--modules','index_daily,etf_flow,policy_news',
                                      root=other),0)
        used = [call.args[1] for call in commands.call_args_list]
        self.assertEqual(used.count('fetch'), 1)
        self.assertTrue({'write-tree','push','ls-remote'}.isdisjoint(used))
        timing = self.timing(other)
        self.assertEqual(timing['wind'], {})
        self.assertTrue({'collection','publication_validation','radar_validation','remote_readback'}.isdisjoint(
            row['stage'] for row in timing['stages']))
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
        self.assertEqual(set(files), {'README.md', SOURCE_MANIFEST, RADAR_MANIFEST_PATH, SCREEN_PATH, path, *STOCK_OUTPUTS})
        screen = self.read_radar(first)
        self.assertEqual(screen['indices']['rows'][0]['close'], 100.0)
        self.assertEqual(screen['indices']['coverage']['observed']['turn'], 0)
        self.assertIsNone(screen['breadth']['row'])
        self.assertEqual(screen['drilldown']['etf_flow']['status'], 'deferred')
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
        sectors = pd.DataFrame([dict(date='2026-12-02', level=1, wind_code='801010.SI', pct_chg=1.5)])
        remote_store.put('sector_rotation', '2026-12-02', sectors, ['date', 'level', 'wind_code'])
        stocks = pd.DataFrame([dict(date='2026-12-02', wind_code='000001.SZ', trade_status='交易',
                                    pct_chg=2., amt=1e8, mkt_cap_ard=1e9, sw_l1='801010.SI')])
        remote_store.put('stock_daily','2026-12-02',stocks,['date','wind_code'])
        self.assertEqual(self.cli('publish',root=other),0)
        git(self.root, 'remote', 'set-url', '--push', 'origin', str(self.remote))
        self.assertEqual(self.cli('publish'), 0)
        git(self.remote, 'merge-base', '--is-ancestor', pending, MAIN)
        self.assertEqual(git(self.remote, 'show', 'main:notes.md'), b'Upstream research notes\n')
        snapshot = json.loads(git(self.remote,'show','main:data/manifest.json'))['modules']
        self.assertTrue({'index_daily','futures_daily','etf_flow'}.issubset(snapshot))
        self.assertEqual(oid(self.root, 'HEAD'), oid(self.remote, MAIN))
        screen = self.read_radar(oid(self.remote, MAIN))
        self.assertEqual(screen['indices']['rows'][0]['close'], 100.0)
        self.assertEqual(screen['drilldown']['sector_rotation']['coverage']['observed']['pct_chg'], 1)
        stock = json.loads(git(self.remote, 'show', 'main:'+screen['stock_screen']['path']))
        self.assertEqual(stock['coverage']['valid_returns'],1)
        self.assertEqual(stock['source']['sha256'],snapshot['stock_daily']['2026-12-02']['sha256'])
        merged = oid(self.remote, MAIN)
        self.assertEqual(self.cli('publish'), 0)
        self.assertEqual(oid(self.remote, MAIN), merged)

    def test_same_day_revision_and_late_disclosure(self):
        self.assertEqual(self.cli('publish'), 0)
        before = oid(self.remote, MAIN)
        day = '2026-12-02'
        corrected = pd.DataFrame([dict(date=day, wind_code='000300.SH', close=101.5,
                                       fetched_at_bjt='2026-12-02T18:01:00+08:00')])
        self.store.put('index_daily', day, corrected, ['date', 'wind_code'])
        etf = pd.DataFrame([dict(date=day, wind_code='510300.SH', nav=4.7, nav_source_confirmed=True,
                                 estimated_net_creation_cny=1320.0, fetched_at_bjt='2026-12-02T18:02:00+08:00')])
        self.store.put('etf_flow', day, etf, ['date', 'wind_code'])
        self.assertEqual(self.cli('publish'), 0)
        after = oid(self.remote, MAIN)
        self.assertNotEqual(before, after)
        self.assertEqual(self.read_radar(before)['indices']['rows'][0]['close'], 100.0)
        screen = self.read_radar(after)
        self.assertEqual(screen['indices']['rows'][0]['close'], 101.5)
        self.assertEqual(screen['indices']['acquired_at_bjt'], '2026-12-02T18:01:00+08:00')
        self.assertEqual(screen['drilldown']['etf_flow']['status'], 'complete')
        self.assertEqual(screen['drilldown']['etf_flow']['coverage']['nav_source_confirmed_rows'], 1)
        self.assertEqual(self.cli('publish'), 0)
        self.assertEqual(after, oid(self.remote, MAIN))

    def test_failed_push_retries_exact_commit(self):
        git(self.root, 'remote', 'set-url', '--push', 'origin', str(self.root.parent/'missing.git'))
        self.assertEqual(self.cli('publish'), 1)
        pending = oid(self.root, 'HEAD')
        self.assertNotEqual(pending, oid(self.remote, MAIN))
        git(self.root, 'remote', 'set-url', '--push', 'origin', str(self.remote))
        self.assertEqual(self.cli('publish'), 0)
        self.assertEqual(oid(self.remote, MAIN), pending)
        self.read_radar(pending)
        timing = self.timing()
        gate = next(row for row in timing['stages'] if row['stage'] == 'publication_validation')
        self.assertEqual((gate['checked'],gate['reused']), (0,1))
        self.assertIn('remote_readback', [row['stage'] for row in timing['stages']])

    def test_publication_checks_new_derived_partition_and_reuses_verified_blob(self):
        self.assertEqual(self.cli('publish'), 0)
        day = '2026-12-02'
        frame = pd.DataFrame([dict(date=day, wind_code='000300.SH', close=100.0)])
        self.store.put('analysis/index_forward_labels', day, frame, ['date','wind_code'])
        self.assertEqual(self.cli('publish'), 0)
        event = next(row for row in self.timing()['stages'] if row['stage'] == 'publication_validation')
        self.assertEqual((event['checked'],event['reused']), (1,1))
        previous = oid(self.remote, MAIN)
        self.store.reload()
        self.store.status('index_daily', day)['observed']['close'] = 0
        self.store.save()
        with self.assertRaisesRegex(ValueError, 'coverage'):
            self.cli('publish')
        self.assertEqual(oid(self.remote, MAIN), previous)

    def test_validation_checks_the_bytes_that_were_actually_staged(self):
        before = oid(self.remote, MAIN)
        path = self.store.path('index_daily','2026-12-02')

        def changed_before_stage(root, *args, **options):
            if args[0]=='add' and options.get('index') is not None:
                path.write_bytes(b'changed before staging')
            return git(root, *args, **options)

        with patch('equity_publish.git', side_effect=changed_before_stage):
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                self.cli('publish')
        self.assertEqual(oid(self.remote, MAIN), before)
        self.assertEqual(oid(self.root, 'HEAD'), before)

    def test_same_manifest_with_corrupt_tracked_partition_does_not_skip(self):
        self.assertEqual(self.cli('publish'), 0)
        before = oid(self.remote, MAIN)
        path = self.store.path('index_daily','2026-12-02')
        path.write_bytes(b'changed active partition')
        with self.assertRaisesRegex(ValueError, '本地被修改'):
            self.cli('go','--through', self.store.cutoff, '--modules', 'index_daily')
        self.assertEqual(oid(self.remote, MAIN), before)

    def test_conflicting_revisions_keep_remote_screen_and_local_pending_commit(self):
        self.assertEqual(self.cli('publish'), 0)
        other = self.root.parent/'other'
        git(self.root.parent, 'clone', str(self.remote), str(other))
        self.identity(other)
        day = '2026-12-02'
        frame = pd.DataFrame([dict(date=day, wind_code='000300.SH', close=101.0)])
        self.store.put('index_daily', day, frame, ['date', 'wind_code'])
        git(self.root, 'remote', 'set-url', '--push', 'origin', str(self.root.parent/'missing.git'))
        self.assertEqual(self.cli('publish'), 1)
        pending = oid(self.root, 'HEAD')
        Store(other/'data').put('index_daily', day, frame.assign(close=102.0), ['date', 'wind_code'])
        self.assertEqual(self.cli('publish', root=other), 0)
        remote = oid(self.remote, MAIN)
        git(self.root, 'remote', 'set-url', '--push', 'origin', str(self.remote))
        self.assertEqual(self.cli('publish'), 1)
        self.assertEqual(oid(self.root, 'HEAD'), pending)
        self.assertEqual(oid(self.remote, MAIN), remote)
        self.assertEqual(self.read_radar(remote)['indices']['rows'][0]['close'], 102.0)

    def test_failed_validation_leaves_remote_unchanged(self):
        previous = oid(self.remote, MAIN)
        self.store.path('index_daily','2026-12-02').unlink()
        with self.assertRaises(FileNotFoundError):
            self.cli('publish')
        self.assertEqual(oid(self.remote, MAIN), previous)


if __name__ == '__main__':
    unittest.main()
