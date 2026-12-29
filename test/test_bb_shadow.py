import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

# INTENT-TEST: LOOP-BB-SHADOW-044
BIN = Path(__file__).resolve().parents[1] / 'bin'
TARGET = 'sample-test'
COUNTS = {'tests': 1, 'assertions': 2, 'pass': 2, 'fail': 0, 'error': 0}


class BbShadowTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.bin = self.root / 'bin'
        shutil.copytree(BIN, self.bin, ignore=shutil.ignore_patterns('__pycache__'))
        self.loop = self.bin / 'sublime-loop'
        self.real_loop = self.bin / 'real-loop'
        self.loop.rename(self.real_loop)
        self.loop.write_text(f'''#!{sys.executable}
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if 'status' in args:
    print('{{"status": "ready"}}')
elif 'check' in args:
    path = Path(os.environ['TEST_JVM_RECEIPT'])
    if state := os.environ.get('KAOCHA_SUBLIME_FOCUS_FILE'):
        Path(state).write_text(json.dumps(dict(command='check', root=str(path.parents[1]),
                                              running=True, started=False, env_key='jvm',
                                              targets=['{TARGET}'])) + chr(10))
    print(path.read_text().strip())
    print('JVM diagnostics', file=sys.stderr)
    sys.exit({{'pass': 0, 'fail': 1, 'unknown': 2}}[json.loads(path.read_text())['status']])
else:
    os.execv({str(self.real_loop)!r}, [{str(self.real_loop)!r}, *args])
''')
        self.loop.chmod(0o755)
        self.cache = self.root / '.dev-loop/bb'
        self.cache.mkdir(parents=True)
        self.receipt = self.cache.parent / 'result-mock.json'
        self.jvm = dict(root=str(self.root), wrapper_receipt=str(self.receipt),
                        counts=COUNTS, status='pass', wall_s=0.08,
                        slowest=[{'test': TARGET + '/works'}])
        self.write_receipt()
        (self.root / 'deps.edn').write_text('{}')
        self.pin = self.root / '.bb-version'
        self.pin.write_text('1.13.224\n')
        self.bb = self.bin / 'bb'
        self.bb.write_text(f'''#!{sys.executable}
import json, os, sys, time
from pathlib import Path
if sys.argv[1:] == ['--version']:
    print('babashka v' + os.environ.get('TEST_BB_VERSION', '1.13.224'))
elif '-e' in sys.argv:
    assert os.getsid(0) == os.getpgrp() != os.getpid()
    expression = sys.argv[-1]
    if 'namespace-in' in expression:
        print(json.dumps(dict.fromkeys(json.load(sys.stdin), '{TARGET}')))
    else:
        import re
        print(re.search(r'census-[0-9a-f]+', expression)[0] + ' 1')
else:
    assert sys.stdin.read() == ''
    assert os.nice(0) >= 10
    assert os.getsid(0) == os.getpgrp()
    if os.environ.get('TEST_BB_SLEEP'):
        time.sleep(30)
    if os.environ.get('TEST_BB_CRASH'):
        sys.exit(17)
    result = Path(sys.argv[sys.argv.index('--result-file') + 1])
    counts = {COUNTS!r}
    counts.update(json.loads(os.environ.get('TEST_BB_COUNTS', '{{}}')))
    result.write_text(json.dumps({{'status': 'pass', 'counts': counts,
                                  'test-evidence-complete': True,
                                  'tests': [os.environ.get('TEST_BB_MEMBER', '{TARGET}/works')]}}))
    print('Babashka diagnostics', file=sys.stderr)
''')
        self.bb.chmod(0o755)
        self.env = dict(os.environ, KAOCHA_SUBLIME_STATE_DIR=str(self.root / 'stats'),
                        TEST_JVM_RECEIPT=str(self.receipt), HOME=str(self.root))
        # An empty PATH entry cannot accidentally find the system bb when testing a missing binary.
        self.env['PATH'] = os.pathsep.join((str(self.bin), str(Path(sys.executable).parent), os.defpath))
        sys.path.insert(0, str(BIN))
        self.addCleanup(sys.path.remove, str(BIN))
        from sublime_bb import environment_key
        self.key = environment_key(self.root, b'{}', ':test', '1.13.224', str(self.root))
        (self.cache / 'classpath').write_text(str(self.root))
        (self.cache / 'empty-bb.edn').write_text('{}')
        (self.cache / 'census.json').write_text(json.dumps(dict(
            env_key=self.key, namespaces=[dict(ns=TARGET, loads=True)])))

    def write_receipt(self):
        self.receipt.write_text(json.dumps(self.jvm))

    def run_tool(self, tool, *args, env=None):
        return subprocess.run([str(tool), '--root', str(self.root), *args],
                              cwd=self.root, env=self.env if env is None else env,
                              capture_output=True, text=True, timeout=10)

    def focus(self, *args):
        return self.run_tool(self.bin / 'test-focus', *args, TARGET)

    def shadow_rows(self, count):
        log = Path(self.env['KAOCHA_SUBLIME_STATE_DIR']) / 'stats.jsonl'
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if log.is_file():
                rows = [json.loads(line) for line in log.read_text().splitlines()]
                shadow = [row for row in rows if row['runtime'] == 'shadow']
                if len(shadow) >= count:
                    return shadow
            time.sleep(0.02)
        shadow_log = self.cache / 'shadow.log'
        self.fail(shadow_log.read_text() if shadow_log.is_file() else 'shadow did not start')

    def test_shadow_preserves_jvm_output(self):
        for status, code in [('pass', 0), ('fail', 1), ('unknown', 2)]:
            with self.subTest(status=status):
                self.jvm['status'] = status
                self.write_receipt()
                off = self.focus('--runtime', 'jvm')
                on = self.focus('--runtime', 'shadow')
                self.assertEqual((code, off.stdout, off.stderr), (on.returncode, on.stdout, on.stderr))
                row = self.shadow_rows(code + 1)[-1]
                (self.cache / 'dropped.jsonl').unlink(missing_ok=True)
                if status == 'unknown':
                    self.assertIsNone(row['agree'])
                    self.assertEqual(row['skip_reason'], 'incomplete-evidence')
        implicit = self.focus()
        explicit = self.focus('--runtime', 'jvm')
        self.assertEqual((implicit.returncode, implicit.stdout, implicit.stderr),
                         (explicit.returncode, explicit.stdout, explicit.stderr))
        (self.root / '.bb-first').write_text('shadow\n')
        alias = self.root / 'root-alias'
        alias.symlink_to(self.root, target_is_directory=True)
        on = self.focus('--root', str(alias))
        off = self.focus('--runtime', 'jvm')
        self.assertEqual((off.returncode, off.stdout, off.stderr), (on.returncode, on.stdout, on.stderr))
        self.shadow_rows(4)

        archive = self.root / 'custom' / 'receipts'
        archive.mkdir(parents=True)
        self.receipt = archive / 'result-mock.json'
        self.jvm['wrapper_receipt'] = self.env['TEST_JVM_RECEIPT'] = str(self.receipt)
        self.write_receipt()
        self.assertEqual(self.focus('--runtime', 'shadow').returncode, 2)
        self.assertEqual(self.shadow_rows(5)[-1]['skip_reason'], 'incomplete-evidence')
        self.assertFalse((archive.parent / '.dev-loop').exists())

    def test_shadow_does_not_wait_for_bb(self):
        drop_path = self.cache / 'dropped.jsonl'
        for index, behavior in enumerate(('TEST_BB_SLEEP', 'TEST_BB_CRASH'), 1):
            with self.subTest(behavior=behavior):
                drop_path.unlink(missing_ok=True)
                env = dict(self.env, **{behavior: '1'})
                with subprocess.Popen([self.bin / 'test-focus', '--root', self.root,
                                       '--runtime', 'shadow', '--timeout', '0.8', TARGET],
                                      cwd=self.root, env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True) as process:
                    self.assertEqual(json.loads(process.stdout.readline()), self.jvm)
                    self.assertEqual(process.communicate(timeout=0.2), ('', 'JVM diagnostics\n'))
                    self.assertEqual(process.returncode, 0)
                row = self.shadow_rows(index)[-1]
                self.assertIsNone(row['agree'])
                self.assertEqual(row['bb']['verdict'], 'error')
                self.assertEqual(row['skip_reason'], 'incomplete-evidence')
                reason = 'shadow-timeout' if index == 1 else 'shadow-crash'
                self.assertEqual(json.loads(drop_path.read_text())['reason'], reason)

        drop_path.unlink(missing_ok=True)
        self.jvm.update(status='unknown', counts=None)
        self.write_receipt()
        self.env['TEST_BB_CRASH'] = '1'
        done = self.focus('--runtime', 'shadow')
        self.assertEqual(done.returncode, 2)
        row = self.shadow_rows(3)[-1]
        self.assertEqual((row['jvm']['verdict'], row['bb']['cause']), ('error', 'crash'))
        self.assertIsNone(row['agree'])
        self.assertEqual(row['skip_reason'], 'incomplete-evidence')
        self.assertEqual(json.loads(drop_path.read_text())['reason'], 'shadow-crash')

    # INTENT-TEST: LOOP-BB-FIRST-CENSUS-050
    def first_census(self):
        (self.cache / 'census.json').unlink()
        (self.root / '.bb-first').write_text('shadow\n')
        (self.root / 'test').mkdir()
        (self.root / 'test/sample_test.clj').write_text('(ns sample-test)')
        clojure = self.bin / 'clojure'
        clojure.write_text(f'''#!{sys.executable}
from pathlib import Path
import os, sys, time
with Path('census-calls').open('a') as log:
    print(' '.join(sys.argv[1:]), file=log)
if os.environ.get('TEST_CENSUS_FAIL'):
    print('first error line\\nsecond error line', file=sys.stderr)
    sys.exit(1)
deadline = time.monotonic() + 5
while not Path('release-census').exists():
    if time.monotonic() >= deadline:
        sys.exit('census was never released by the test')
    time.sleep(0.02)
print(Path('test').resolve())
''')
        clojure.chmod(0o755)

    def test_shadow_first_check_builds_census_after_answer(self):
        self.first_census()
        for _ in range(2):
            result = self.focus('--aliases', ':test:dev')
            self.assertEqual((result.returncode, json.loads(result.stdout), result.stderr),
                             (0, self.jvm, 'JVM diagnostics\n'))
            self.assertFalse((self.cache / 'census.json').exists())
        (self.root / 'release-census').touch()
        self.assertEqual([row['agree'] for row in self.shadow_rows(2)], [True, True])
        self.assertEqual(self.focus('--aliases', ':test:dev').returncode, 0)
        self.assertIs(self.shadow_rows(3)[-1]['agree'], True)
        self.assertEqual((self.root / 'census-calls').read_text(), '-Spath -M:test:dev\n')

    def test_shadow_first_census_failure(self):
        self.first_census()
        self.env['TEST_CENSUS_FAIL'] = '1'
        result = self.focus('--aliases', ':test:dev')
        self.assertEqual((result.returncode, json.loads(result.stdout), result.stderr),
                         (0, self.jvm, 'JVM diagnostics\n'))
        row = self.shadow_rows(1)[0]
        self.assertEqual((row['skip_reason'], row['agree']), ('no-census', None))
        lines = (self.cache / 'shadow.log').read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn(f'sublime-loop bb-census --root {self.root} --aliases :test:dev', lines[0])
        self.assertIn('first error line second error line', lines[0])

    def test_shadow_stale_census_is_not_rebuilt(self):
        (self.root / 'deps.edn').write_text('{:paths ["src"]}')
        self.assertEqual(self.focus('--runtime', 'shadow').returncode, 0)
        self.assertEqual(self.shadow_rows(1)[0]['skip_reason'], 'stale-census')
        self.assertNotIn('could not build census', (self.cache / 'shadow.log').read_text())

    def test_shadow_drops_disagreements(self):
        self.env['TEST_BB_MEMBER'] = TARGET + '/different'
        done = self.focus('--runtime', 'shadow')
        self.assertEqual(done.returncode, 0, done.stderr)
        row = self.shadow_rows(1)[0]
        self.assertEqual((row['jvm']['verdict'], row['bb']['verdict']), ('pass', 'pass'))
        self.assertEqual((row['jvm']['assertions'], row['bb']['assertions']), (2, 2))
        self.assertIs(row['agree'], False)
        drop = json.loads((self.cache / 'dropped.jsonl').read_text())
        self.assertEqual((drop['ns'], drop['reason'], drop['env_key']),
                         (TARGET, 'shadow-disagree', self.key))
        self.assertIn('at', drop)
        self.assertEqual(json.loads(self.receipt.read_text()), self.jvm)
        self.assertIn('Babashka diagnostics', (self.cache / 'shadow.log').read_text())

        drop_path = self.cache / 'dropped.jsonl'
        del self.env['TEST_BB_MEMBER']
        self.jvm.pop('slowest')
        self.write_receipt()
        for index, counts in enumerate(({'tests': 2}, {'pass': 1, 'assertions': 1}), 2):
            with self.subTest(counts=counts):
                drop_path.unlink(missing_ok=True)
                self.env['TEST_BB_COUNTS'] = json.dumps(counts)
                done = self.focus('--runtime', 'shadow')
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIs(self.shadow_rows(index)[-1]['agree'], False)
                self.assertEqual(json.loads(drop_path.read_text())['ns'], TARGET)

    def test_shadow_skip_reasons(self):
        cases = [
            ('jvm-only:--repeat', ('--aliases', ':test', '--timeout', '2', '--slowest', '2',
                                   '--max-check-minutes', '8', '--repeat', '2'), TARGET),
            ('not-a-candidate', (), 'other-test'),
            ('pin-mismatch', (), TARGET),
            ('no-pin', (), TARGET),
            ('no-bb', (), TARGET),
        ]
        for index, (reason, flags, target) in enumerate(cases, 1):
            with self.subTest(reason=reason):
                env = dict(self.env)
                if reason == 'pin-mismatch':
                    self.pin.write_text('1.13.219')
                if reason in ('no-pin', 'no-bb'):
                    self.pin.unlink(missing_ok=True)
                if reason == 'no-bb':
                    self.pin.write_text('1.13.224')
                    self.bb.unlink()
                    # Keep the wrapper's tools available without including any installed bb.
                    for command in ('bash', 'dirname', 'mktemp', 'cat', 'rm'):
                        (self.bin / command).symlink_to(shutil.which(command))
                    (self.bin / 'python3').symlink_to(sys.executable)
                    env['PATH'] = str(self.bin)
                done = self.run_tool(self.bin / 'test-focus', '--runtime', 'shadow', *flags, target, env=env)
                self.assertEqual(done.returncode, 0, done.stderr)
                row = self.shadow_rows(index)[-1]
                self.assertEqual((row['skip_reason'], row['agree'], row['bb']), (reason, None, None))
        self.assertFalse((self.cache / 'dropped.jsonl').exists())
        direct = subprocess.run([self.loop, 'bb-shadow', '--root', self.root, '--jvm-receipt',
                                 self.receipt, '--repeat', '2', TARGET], cwd=self.root, env=self.env,
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(0, direct.returncode, direct.stdout + direct.stderr)
        self.assertEqual(self.shadow_rows(6)[-1]['skip_reason'], 'jvm-only:--repeat')

    def test_shadow_stats_count_each_check_once(self):
        self.focus('--runtime', 'jvm')
        for index in range(1, 4):
            self.receipt = self.cache.parent / f'result-mock-{index}.json'
            self.jvm['wrapper_receipt'] = self.env['TEST_JVM_RECEIPT'] = str(self.receipt)
            self.write_receipt()
            self.focus('--runtime', 'shadow')
            self.shadow_rows(index)
            self.env['TEST_BB_MEMBER'] = TARGET + '/different'
        self.assertEqual(self.shadow_rows(3)[-1]['skip_reason'], 'dropped')
        result = self.run_tool(self.loop, 'stats', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report['bb_eligible_share'], 0.25)
        self.assertEqual(report['shadow'], {'agree': 1, 'disagree': 1, 'skipped': 1})
        self.assertEqual(report['runtimes']['jvm']['checks'], 4)

    def test_shadow_deadline_kills_group(self):
        from sublime_shadow import supervise

        child = self.root / 'child-completed'
        code = ('import subprocess, sys, time; '
                'subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]]); '
                'time.sleep(30)')
        descendant = 'import sys, time; time.sleep(0.5); open(sys.argv[1], "w").close()'
        spawn, _, _ = code.partition('; time.sleep(30)')
        for leader, expected in ((code, None), (spawn, 0)):
            with self.subTest(leader=leader), tempfile.TemporaryFile() as output:
                self.assertEqual(supervise([sys.executable, '-c', leader, descendant, str(child)],
                                           output, 0.25), expected)
                time.sleep(0.55)
                self.assertFalse(child.exists())
