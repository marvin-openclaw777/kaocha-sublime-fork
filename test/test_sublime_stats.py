"""Tests for the per-user focused-check log and report."""
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_sublime_loop import SCRIPT, cli


# INTENT-TEST: LOOP-BB-STATS-041
class StatsTest(unittest.TestCase):
    def setUp(self):
        # Use an isolated HOME and a HOME-relative state override for every writer.
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(home),
                                     KAOCHA_SUBLIME_STATE_DIR='~/.state-test'))
        self.log = home / '.state-test' / 'stats.jsonl'
        self.log.parent.mkdir()
        self.root = home / 'project'
        self.root.mkdir()
        (self.root / 'deps.edn').write_text('{}')

    def run_loop(self, *args):
        return subprocess.run([SCRIPT, *args], cwd=self.root, capture_output=True, text=True,
                              timeout=20)

    def rows(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def fixture(self):
        now = datetime.now(timezone.utc)
        start = now - timedelta(minutes=45)
        rows = []

        def check(minutes, runtime, wall, *, root=self.root, **extra):
            rows.append(dict(at=(start + timedelta(minutes=minutes)).isoformat(),
                             root=str(root), runtime=runtime, wall_s=wall,
                             jvm_running=False, jvm_started=False, **extra))

        check(0, 'bb', 1)
        check(2, 'bb', 5)
        check(5, 'jvm', 2, route_reason='needs-jdbc')
        check(6, 'bb', 3, replay_eligible=True)
        check(12, 'shadow', 8, agree=False, targets=['a.core-test/sample', 'z.test'])
        check(13, 'jvm', 4, route_reason='needs-jdbc', replay_eligible=True)
        check(14, 'jvm', 6, route_reason='forced-jvm')
        check(31, 'bb', 2, root=self.root.parent / 'other')
        rows[2]['jvm_started'] = True
        rows[3]['jvm_running'] = True
        self.log.write_text('\n'.join(map(json.dumps, rows[::-1])) + '\n{partial\n')

    def test_stats_fixture(self):
        self.fixture()
        result = self.run_loop('stats', '--all', '--json')
        self.assertEqual(0, result.returncode, result.stderr + result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual({'bb': {'checks': 4, 'median_s': 2.5, 'p90_s': 5},
                          'jvm': {'checks': 3, 'median_s': 4, 'p90_s': 6},
                          'shadow': {'checks': 1, 'median_s': 8, 'p90_s': 8}},
                         report['runtimes'])
        self.assertEqual(.5, report['bb_share'])
        self.assertEqual(.75, report['bb_eligible_share'])
        self.assertEqual(2, report['jvm_starts_avoided'])
        self.assertEqual(20, report['jvm_gb_minutes_not_held'])
        self.assertEqual({'checks': 1, 'namespaces': ['a.core-test', 'z.test']},
                         report['disagreements'])
        self.assertEqual({'needs-jdbc': 2, 'forced-jvm': 1}, report['jvm_route_reasons'])
        self.assertEqual([str((self.root.parent / 'other').resolve())], report['roots_without_jvm_start'])
        human = self.run_loop('stats', '--all').stdout
        for line in ('bb: 4 checks, median 2.500 s, p90 5.000 s',
                     'Served by bb: 50.0%', 'Could be served by bb: 75.0%',
                     'JVM starts avoided: 2', 'GB-minutes of JVM not held: 20.00',
                     '1 GB, Part A', 'Disagreements: 1 (a.core-test, z.test)',
                     'needs-jdbc: 2', 'forced-jvm: 1', 'no JVM started this session'):
            self.assertIn(line, human)

    # INTENT-TEST: LOOP-BB-LAZY-047
    def test_stats_session_reports_first_start(self):
        self.fixture()
        rows = [json.loads(line) for line in self.log.read_text().splitlines()[:-1]]
        first = next(row for row in rows if row.get('jvm_started'))
        first['targets'] = ['a.core-test/case']
        later = next(row for row in rows if row.get('route_reason') == 'forced-jvm')
        later['jvm_started'] = True
        later['targets'] = ['later.core-test']
        self.log.write_text(''.join(json.dumps(row) + '\n' for row in rows))

        human = self.run_loop('stats', '--all').stdout
        self.assertIn('session is the period shown', human)
        self.assertIn(f"{self.root}: JVM started at {first['at']} by a.core-test (needs-jdbc)", human)
        self.assertIn(f"{self.root.parent / 'other'}: no JVM started this session", human)
        self.assertNotIn('later.core-test', human)
        scoped = self.run_loop('stats', '--all', '--since', '20m').stdout
        self.assertIn('--since 20m', scoped)
        self.assertNotIn('JVM started at', scoped)
        self.assertIn('no JVM started this session', scoped)

    def test_stats_scope(self):
        self.fixture()
        for args in (['stats'], ['--root', str(self.root), 'stats']):
            report = json.loads(self.run_loop(*args, '--json').stdout)
            self.assertEqual(1, report['jvm_starts_avoided'])
            self.assertEqual(5, report['jvm_gb_minutes_not_held'])
        report = json.loads(self.run_loop('stats', '--all', '--since', '20m', '--json').stdout)
        self.assertEqual(1, report['runtimes']['bb']['checks'])
        self.assertEqual(0, report['runtimes']['jvm']['checks'])
        self.assertEqual(2, self.run_loop('stats', '--all', '--root', '.', '--json').returncode)

    def test_stats_resolves_symlinked_roots(self):
        real = self.root.resolve()
        alias = self.root.parent / 'project-link'
        alias.symlink_to(real, target_is_directory=True)
        start = datetime.now(timezone.utc) - timedelta(minutes=10)

        for stored, queried in ((alias, real), (real, alias)):
            with self.subTest(stored=stored, queried=queried):
                rows = [
                    dict(at=(start + timedelta(minutes=minute)).isoformat(), root=str(root),
                         runtime=runtime, jvm_running=False, jvm_started=runtime == 'jvm')
                    for minute, root, runtime in
                    ((0, stored, 'bb'), (2, queried, 'bb'), (5, queried, 'jvm'))
                ]
                self.log.write_text(''.join(json.dumps(row) + '\n' for row in rows))
                for scope in (('--root', str(queried)), ('--all',)):
                    result = self.run_loop('stats', *scope, '--json')
                    self.assertEqual(0, result.returncode, result.stderr)
                    report = json.loads(result.stdout)
                    self.assertEqual(2, report['runtimes']['bb']['checks'])
                    self.assertEqual(1, report['runtimes']['jvm']['checks'])
                    self.assertEqual(1, report['jvm_starts_avoided'])
                    self.assertEqual(5, report['jvm_gb_minutes_not_held'])
                    self.assertEqual([], report['roots_without_jvm_start'])

    def test_concurrent_append(self):
        script = (
            'import sys\n'
            'from sublime_stats import append_check\n'
            'for i in range(40):\n'
            '    append_check(dict(root=sys.argv[1], runtime="bb", targets=[str(i) + "x"*7000]))\n'
        )
        with subprocess.Popen([sys.executable, '-c', script, '/first'], cwd=SCRIPT.parent) as a:
            with subprocess.Popen([sys.executable, '-c', script, '/second'], cwd=SCRIPT.parent) as b:
                self.assertEqual(0, a.wait(timeout=10))
                self.assertEqual(0, b.wait(timeout=10))
        rows = self.rows()
        self.assertEqual(80, len(rows))
        for root in ('/first', '/second'):
            self.assertEqual(set(range(40)), {int(r['targets'][0].split('x')[0])
                                              for r in rows if r['root'] == root})
        self.assertTrue(all(len(line) < 4096 for line in self.log.read_bytes().splitlines()))

    def test_logging_failure_preserves_check(self):
        self.log.mkdir()
        redirected = io.StringIO()
        errors = io.StringIO()
        with patch.object(cli.Loop, 'command', return_value={'status': 'fail', 'counts': {'tests': 1}}):
            with contextlib.redirect_stdout(redirected), contextlib.redirect_stderr(errors):
                code = cli.main(['--root', str(self.root), 'check', 'a.core-test'])
        self.assertEqual(1, code)
        self.assertEqual('fail', json.loads(redirected.getvalue())['status'])
        self.assertIn('test-focus: FAIL', errors.getvalue())
        self.assertNotIn('stats', errors.getvalue())
        self.log.rmdir()
        result = self.run_loop('check', 'a.core-test')
        self.assertEqual(2, result.returncode)
        self.assertEqual(1, self.rows()[0]['log_errors'])
        self.assertEqual('unknown', self.rows()[0]['status'])

    def test_focus_cold_start_and_retry(self):
        # Simulate the subprocess entry points with a fake first check that loses the
        # JVM after status, then a boot and passing check. Use the real report hook.
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        for name in ('test-focus', 'sublime_stats.py'):
            shutil.copy2(SCRIPT.with_name(name), bin_dir)
        mock_loop = bin_dir / 'sublime-loop'
        mock_loop.write_text(f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, {str(SCRIPT.parent)!r})
from sublime_stats import record_receipt
command = next(arg for arg in sys.argv[3:] if arg in ('status', 'up', 'check'))
root = Path(sys.argv[2])
first = not (root / 'up').exists()
receipt = dict(root=str(root), wall_s=2, status='ready')
if command == 'up':
    (root / 'up').touch()
if command == 'check':
    receipt.update(status='pass', counts=dict(tests=1))
    if first:
        receipt.update(status='unknown', error='no owned test process; run sublime-loop up')
loop = SimpleNamespace(root=root, stats_running=command == 'status' or not first,
                       stats_started=command == 'up' and first, stats_env_key='env')
record_receipt(loop, command, ['a.core-test'], receipt)
print(json.dumps(receipt))
sys.exit(2 if receipt['status'] == 'unknown' else 0)
""")
        mock_loop.chmod(0o755)
        for started in (True, False):
            result = subprocess.run([bin_dir / 'test-focus', '--root', self.root, 'a.core-test'],
                                    cwd=self.root, capture_output=True, text=True, timeout=20)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual('pass', json.loads(result.stdout)['status'])
            row = self.rows()[-1]
            self.assertEqual(started, row['jvm_started'])
            self.assertTrue(row['jvm_running'])
            self.assertEqual('env', row['env_key'])
            self.assertEqual(['a.core-test'], row['targets'])
        self.assertEqual(2, len(self.rows()))
