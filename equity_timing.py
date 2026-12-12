"""Local timing and Wind SDK request counts for a foreground command."""
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import sys
from time import perf_counter


class RunTiming:
    def __init__(self):
        self.started = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='seconds')
        self.clock = perf_counter()
        self.stages = []
        self.wind = defaultdict(Counter)

    @contextmanager
    def stage(self, name, **scope):
        started = perf_counter()
        item = {'stage': name, **scope}
        self.stages.append(item)
        try:
            yield item
        finally:
            item['seconds'] = round(perf_counter() - started, 6)

    @contextmanager
    def sdk_call(self, method):
        started = perf_counter()
        count = self.wind[method]
        count['sdk_calls'] += 1
        try:
            yield
        finally:
            count['sdk_seconds'] += perf_counter() - started

    def report(self, command, log, result):
        by_api = {method: {'sdk_calls': stats['sdk_calls'], 'cache_hits': stats['cache_hits'],
                           'suppressed': stats['suppressed'], 'sdk_seconds': round(stats['sdk_seconds'], 6)}
                  for method, stats in sorted(self.wind.items())}
        record = dict(command=command, started_bjt=self.started, result=result,
                      seconds=round(perf_counter() - self.clock, 6), stages=self.stages, wind=by_api)
        payload = json.dumps(record, ensure_ascii=False, separators=(',', ':'))
        print('Timing ' + payload, flush=True)
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open('a', encoding='utf-8') as stream:
                stream.write(payload + '\n')
        except OSError as exc:
            print(f'无法保存本机计时记录：{exc}', file=sys.stderr, flush=True)
