"""Check the generated data status without touching the repository or Wind."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from equity_publish import END, START, readme_status, render_readme, sync_main


def partition(rows, **observed):
    return dict(path='sample.parquet', rows=rows, observed=observed, status='complete')


class ReadmeCoverage(unittest.TestCase):
    def test_quote_coverage_is_distinct_from_settlement_confirmation(self):
        futures = {
            '2026-12-10': dict(partition(16, settle=16, settle_original=11),
                               settlement_check=dict(status='pending', pending=['IF2612.CFE'])),
            '2026-12-11': dict(partition(16, settle=16),
                               settlement_check=dict(status='awaiting_next_session')),
        }
        result = readme_status(dict(base_cutoff='2026-12-01', modules={'futures_daily': futures})).decode()
        self.assertIn('已修订 11 条，仍有 1 条跨日冲突待确认', result)
        self.assertIn('2026-12-11 等待下一交易日', result)
        self.assertEqual(result.count('16/16'), 2)

    def test_rows_count_observations_even_when_module_is_complete(self):
        day = '2026-12-11'
        state = dict(base_cutoff='2026-12-01', modules={
            'index_daily': {day: partition(7)},
            'stock_daily': {day: partition(5583, mkt_cap_ard=5583, maxupordown=0)},
            'sector_rotation': {day: partition(156, pct_chg=155, amt=154, turn=0)},
            'options_surface': {day: partition(2188, iv_pct=601, gamma=660)},
            'analysis/option_expiries': {day: partition(54, atm_iv_pct=16)},
            'futures_daily': {day: partition(16, settle=12)},
            'futures_intraday_5m': {day: partition(768, position=0, oi=768)},
            'futures_intraday_30m': {day: partition(128, position=128)},
            'analysis/index_forward_labels': {'2026-11-13': partition(7)},
        })
        status = readme_status(state).decode()
        self.assertIn('指数日线最近交易日 **2026-12-11**。增量清单含 **9** 个有效分区。', status)
        self.assertIn('| 2026-12-11 | 5583/5583 | 0/5583 | 155/156 | 154/156 | 0/156 |', status)
        self.assertIn('| 2026-12-11 | 601/2188 | 660/2188 | 16/54 | 12/16 | 0/768（oi 768/768） | 128/128 |', status)
        self.assertNotIn('2026-11-13', status)
        self.assertNotIn('各源日期待补模块', status)
        self.assertEqual(status.count('<details>'), status.count('</details>'))
        for table in status.split('\n\n'):
            if table.startswith('|'):
                self.assertEqual(len({line.count('|') for line in table.splitlines()}), 1)

    def test_recent_table_and_unresolved_history_have_different_windows(self):
        days = [f'2026-12-{i:02d}' for i in range(1, 23)]
        state = dict(base_cutoff='2026-11-30', calendar=days, modules={
            'stock_daily': {day: partition(100, mkt_cap_ard=0) for day in reversed(days)},
            'sector_rotation': {days[0]: dict(status='partial', reason='raw receipt must stay local')},
            'margin_financing': {days[1]: dict(status='deferred')},
            'policy_news': {day: dict(status='unavailable') for day in days},
        })
        status = readme_status(state).decode()
        coverage, pending = status.split('<summary>各源日期待补模块</summary>')
        self.assertEqual(coverage.count('| 0/100 | —/100 |'), 20)
        self.assertNotIn(days[0], coverage)
        self.assertNotIn(days[1], coverage)
        self.assertIn('| 2026-12-01 | sector_rotation | — |', pending)
        self.assertIn('| 2026-12-02 | — | margin_financing |', pending)
        self.assertEqual(pending.count('policy_news'), 1)
        self.assertIn('policy_news（22 个源日期）', pending)
        self.assertNotIn('raw receipt', status)

    def test_status_insertion_preserves_newlines_and_sync_only_prints_summary(self):
        state = dict(base_cutoff='2026-12-01', modules={'stock_daily': {'2026-12-02': partition(2)}})
        status = readme_status(state)
        for newline in (b'\n', b'\r\n'):
            original = newline.join([b'before', START, b'old', END, b'after'])
            result = render_readme(original, status)
            self.assertEqual(render_readme(result, status), result)
            self.assertEqual(result, newline.join([b'before', START, b'', *status.splitlines(), b'', END, b'after']))
        output = StringIO()
        with patch('equity_publish.check_main'), patch('equity_publish.oid', return_value='abcd'), \
             patch('equity_publish.git', side_effect=[b'', b'manifest', json.dumps(state).encode()]), \
             redirect_stdout(output):
            sync_main(None, None)
        summary = status.decode().splitlines()[0].replace('**', '')
        self.assertEqual(output.getvalue(), f'远端 origin/main abcd。{summary}\n')
