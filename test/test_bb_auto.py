import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest

BIN = Path(__file__).resolve().parents[1] / 'bin'
NATIVE_BB = shutil.which('bb')
OLD = '2025-01-01T00:00:00Z'
NEW = '2099-01-01T00:00:00Z'


class BbAutoTests(unittest.TestCase):
    def setUp(self):
        self.root = self.scratch_path()
        self.cache = self.root / '.dev-loop/bb'
        self.home = self.root / 'home'
        self.tools = self.root / 'bin'
        self.tools.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), KAOCHA_SUBLIME_STATE_DIR=str(self.home / "stats"),
                        PATH=f'{self.tools}:{os.environ["PATH"]}')
        (self.root / 'deps.edn').write_text('{}')
        self.pin = self.root / '.bb-version'
        self.focus = self.tools / 'test-focus'
        shutil.copy2(BIN / 'test-focus', self.focus)
        shutil.copy2(BIN / 'sublime_stats.py', self.tools)
        self.script('sublime-loop', f'''
printf '%s\n' "$*" >> calls
case " $* " in
  *' bb-check '*|*' bb-note-jvm '*) exec {shlex.quote(str(BIN / 'sublime-loop'))} "$@" ;;
  *' status '*)
    if [ -f cold ] && [ ! -f booted ]; then
      echo '{{"status": "stopped"}}'
    else
      echo '{{"status": "ready"}}'
    fi ;;
  *' up '*) touch booted; echo '{{"status": "ready"}}' ;;
  *' check '*) cat jvm.json; exit "$(cat jvm-code)" ;;
  *) exit 9 ;;
esac
''')

    def scratch_path(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        return Path(scratch.name).resolve()

    def script(self, name, script):
        file = self.tools / name
        file.write_text('#!/bin/sh\n' + script)
        file.chmod(0o755)
        return file

    def invoke(self, tool, *args, cwd=None, env=None):
        return subprocess.run([str(tool), *args], cwd=cwd or self.root, env=env or self.env,
                              text=True, capture_output=True, timeout=15)

    def route(self, *names, runtime='auto', env=None, cwd=None):
        return self.invoke(BIN / 'sublime-loop', 'bb-check', '--runtime', runtime, *names, env=env, cwd=cwd)

    def assert_jvm(self, result, reason):
        self.assertEqual((result.returncode, result.stdout), (75, ''), result)
        self.assertTrue(result.stderr.startswith('test-focus: JVM: '), result)
        self.assertIn(reason, result.stderr)

    def native_census(self):
        version = subprocess.check_output([NATIVE_BB, '--version'], text=True).strip().split(' v')[1]
        self.pin.write_text(version + '\n')
        tests = self.root / 'test'
        tests.mkdir()
        for ns in ('alpha', 'beta'):
            (tests / f'{ns}.clj').write_text(f'''
(ns {ns} (:require [clojure.test :refer [deftest is]]))
(deftest passes (is true))
(deftest red (is false))
(deftest runtime-error (throw (ex-info "runtime error" {{}})))
(deftest crash (System/exit 1))
(deftest slow (Thread/sleep 10000))
''')
        (tests / 'jvm_only.clj').write_text('(ns jvm-only (:import [java.awt.image BufferedImage]))')
        classpath = self.root / 'classpath'
        classpath.write_text(str(tests))
        result = self.invoke(BIN / 'sublime-loop', 'bb-census', '--classpath-file', str(classpath))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.census = json.loads((self.cache / 'census.json').read_text())

    def verify(self, *namespaces, at=OLD, root=None):
        root = (root or self.root).resolve()
        project = hashlib.sha256(bytes(root)).hexdigest()[:16]
        env_key = self.census['env_key']
        path = self.home / f'.local/state/kaocha-sublime/bb/verified/{project}/{env_key}.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(root=str(root), env_key=env_key, at=at,
                                        bb_version=self.census['bb_version'], namespaces=namespaces)))

    def jvm_receipt(self, names, *, status='pass', stage='probe', code=0, errors=0):
        (self.root / 'jvm.json').write_text(json.dumps(dict(
            schema='dev-loop.v1', root=str(self.root), status=status, stage=stage, checks=names,
            counts={'tests': len(names), 'error': errors}, exit=code, path='/same-call-jvm-receipt.edn')) + '\n')
        (self.root / 'jvm-code').write_text(str(code))

    # INTENT-TEST: LOOP-BB-PIN-042
    def test_pin_refusals(self):
        self.assert_jvm(self.route('alpha'), '.bb-version')
        self.pin.write_text('1.13.224\n')
        bb = self.script('bb', "echo 'babashka v1.13.219'\n")
        expected = ('bash <(curl -fsSL https://raw.githubusercontent.com/babashka/babashka/master/install)'
                    ' --version 1.13.224 --dir ~/.local/share/kaocha-sublime/bb/1.13.224')
        self.assert_jvm(self.route('alpha'), '1.13.219')
        denied = self.route('alpha', runtime='bb')
        self.assertEqual(denied.returncode, 2)
        self.assertIn(expected, denied.stderr)
        self.assertIn(expected, json.loads(denied.stdout)['error'])
        bb.unlink()
        (self.tools / 'python3').symlink_to(shutil.which('python3'))
        self.assert_jvm(self.route('alpha', env=dict(self.env, PATH=str(self.tools))), expected)

    def test_exact_pin_resolution(self):
        self.pin.write_text('1.13.224')
        pinned = self.home / '.local/share/kaocha-sublime/bb/1.13.224/bb'
        pinned.parent.mkdir(parents=True)
        wrong = self.script('wrong', "echo 'babashka v1.13.219'\n")
        pinned.symlink_to(wrong)
        self.script('bb', "echo 'babashka v1.13.218'\n")
        self.assert_jvm(self.route('alpha'), '1.13.224')
        self.script('bb', "# matched the pin\necho 'babashka v1.13.224'\n")
        self.script('clojure', f'printf "%s\\n" {shlex.quote(str(self.root))}\n')
        self.cache.mkdir(exist_ok=True)
        (self.cache / 'census.json').write_text('{}')
        (self.cache / 'classpath').write_text(str(self.root))
        self.assert_jvm(self.route('alpha'), 'verified list')

    # INTENT-TEST: LOOP-BB-FIRST-CENSUS-050
    @unittest.skipUnless(NATIVE_BB, 'requires bb')
    def test_auto_first_check_builds_census_before_routing(self):
        version = subprocess.check_output([NATIVE_BB, '--version'], text=True).strip().split(' v')[1]
        self.pin.write_text(version + '\n')
        (self.root / '.bb-first').write_text('auto\n')
        tests = self.root / 'test'
        tests.mkdir()
        (tests / 'alpha.clj').write_text(
            '(ns alpha (:require [clojure.test :refer [deftest is]])) (deftest passes (is true))')
        self.script('clojure', 'echo census >> census-calls\nprintf "%s/test\\n" "$PWD"\n')
        self.jvm_receipt(['alpha/passes'])
        first = self.invoke(self.focus, 'alpha/passes')
        self.assertEqual((first.returncode, first.stdout), (0, (self.root / 'jvm.json').read_text()))
        self.assertIn('verified list', first.stderr)
        self.census = json.loads((self.cache / 'census.json').read_text())
        self.verify('alpha')
        second = self.invoke(self.focus, 'alpha/passes')
        self.assertEqual((second.returncode, json.loads(second.stdout)['runtime']), (0, 'bb'))
        self.assertEqual((self.root / 'census-calls').read_text(), 'census\n')

    def test_auto_first_census_failure(self):
        self.pin.write_text('1.13.224\n')
        (self.tools / 'python3').symlink_to(shutil.which('python3'))
        result = self.route('alpha', '--aliases', ':test:dev', env=dict(self.env, PATH=str(self.tools)))
        self.assert_jvm(result, 'no bb executable found')
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertIn(f'sublime-loop bb-census --root {self.root} --aliases :test:dev', result.stderr)
        self.assertFalse((self.cache / 'census.json').exists())

    # INTENT-TEST: LOOP-BB-LAZY-047
    @unittest.skipUnless(NATIVE_BB, 'requires bb')
    def test_auto_routes(self):
        self.native_census()
        self.assert_jvm(self.route('alpha'), 'verified list')
        self.verify('alpha')
        self.assert_jvm(self.route('alpha/passes', 'jvm-only'), 'jvm-only: java-class')
        self.assert_jvm(self.route('alpha/passes', 'beta'), 'beta: not verified')
        self.assert_jvm(self.route('--perf'), '--perf')
        latest = self.cache / 'last-result.json'
        latest.mkdir()
        self.assert_jvm(self.route('alpha/passes'), 'could not save babashka receipt')
        latest.rmdir()
        self.jvm_receipt(['alpha/passes'])
        plain = self.invoke(self.focus, '--root', '.', 'alpha/passes')
        self.assertEqual(plain.stdout, (self.root / 'jvm.json').read_text())
        (self.root / '.bb-first').write_text('auto\n')
        for options in ((), ('--runtime', 'auto')):
            (self.root / 'calls').unlink()
            served = self.invoke(self.focus, *options, 'alpha/passes')
            self.assertEqual(served.returncode, 0, served.stderr)
            self.assertEqual(json.loads(served.stdout)['runtime'], 'bb')
            calls = (self.root / 'calls').read_text().splitlines()
            self.assertEqual(1, len(calls))
            self.assertIn('bb-check', calls[0])
            self.assertNotIn('up', calls[0].split())
            row = json.loads((self.home / 'stats/stats.jsonl').read_text().splitlines()[-1])
            self.assertEqual(('bb', False, False),
                             (row['runtime'], row['jvm_started'], row['jvm_running']))
        self.assertEqual(self.invoke('git', 'init', '-q').returncode, 0)
        subdir = self.root / 'nested'
        subdir.mkdir()
        nested = self.invoke(self.focus, 'alpha/passes', cwd=subdir)
        self.assertEqual(nested.returncode, 0, nested.stderr)
        self.assertEqual(json.loads(nested.stdout)['root'], str(self.root))
        forced = self.invoke(self.focus, '--root', '.', '--runtime', 'jvm', 'alpha/passes')
        self.assertEqual((forced.stdout, forced.stderr), (plain.stdout, plain.stderr))

    # INTENT-TEST: LOOP-BB-LAZY-047
    @unittest.skipUnless(NATIVE_BB, 'requires bb')
    def test_auto_jvm_route_cold_starts_once(self):
        self.native_census()
        self.verify('alpha')
        (self.root / '.bb-first').write_text('auto\n')
        (self.root / 'cold').touch()
        self.jvm_receipt(['jvm-only'])
        for attempt in range(2):
            result = self.invoke(self.focus, '--root', '.', 'jvm-only')
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn('jvm-only: java-class', result.stderr)
            self.assertEqual(attempt == 0, 'COLD START' in result.stderr)
        commands = (self.root / 'calls').read_text().splitlines()
        self.assertEqual(1, sum(line.endswith(' up') for line in commands))

    @unittest.skipUnless(NATIVE_BB, 'requires bb')
    def test_auto_uses_worktree_verification(self):
        self.native_census()
        self.verify('alpha')
        other = self.scratch_path()
        for source in ('deps.edn', '.bb-version', 'test'):
            path = self.root / source
            if path.is_dir():
                shutil.copytree(path, other / source)
            else:
                shutil.copy2(path, other / source)
        alias = self.root / 'other-worktree'
        alias.symlink_to(other, target_is_directory=True)
        self.script('clojure', f'printf "%s/test\\n" {shlex.quote(str(alias))}\n')
        self.assert_jvm(self.route('alpha/passes', cwd=other), 'sublime-loop parity')
        self.verify('alpha', root=other)
        result = self.route('alpha/passes', cwd=other)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['env_key'], self.census['env_key'])
        self.script('clojure', 'exit 1\n')
        cached = self.route('alpha/passes', cwd=other)
        self.assertEqual(cached.returncode, 0, cached.stderr)
        (other / 'deps.edn').write_text('{:paths ["test"]}')
        self.assert_jvm(self.route('alpha/passes', cwd=other), 'classpath')

    def test_auto_routing_exception(self):
        self.pin.write_text('1.13.224')
        self.script('bb', "echo 'babashka v1.13.224'\n")
        self.cache.mkdir(parents=True)
        (self.cache / 'census.json').write_text('[]')
        (self.cache / 'classpath').write_text(str(self.root))
        self.assert_jvm(self.route('alpha'), 'census')

    # INTENT-TEST: LOOP-BB-SHRINK-043
    @unittest.skipUnless(NATIVE_BB, 'requires bb')
    def test_fallback_drops_whole_selection_after_jvm_pass(self):
        self.native_census()
        self.verify('alpha', 'beta')
        dropped = self.cache / 'dropped.jsonl'
        for var, options, cause, reason in (
                ('crash', (), 'crash', 'without a result'),
                ('slow', ('--timeout', '0.5'), 'timeout', 'exceeded'),
                ('runtime-error', (), 'run', 'runtime error'),
                ('passes', (), 'run', 'fixture runtime error'),
                ('passes', (), 'load', 'broken')):
            with self.subTest(reason=reason):
                dropped.unlink(missing_ok=True)
                if reason == 'fixture runtime error':
                    with (self.root / 'test/beta.clj').open('a') as file:
                        file.write('(clojure.test/use-fixtures :once (fn [_] (throw (ex-info "fixture runtime error" {}))))')
                if reason == 'broken':
                    (self.root / 'test/beta.clj').write_text('(ns beta) (throw (ex-info "broken" {}))')
                names = ['alpha/passes', f'beta/{var}']
                self.jvm_receipt(names)
                result = self.invoke(self.focus, '--root', '.', '--runtime', 'auto', *options, *names)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)['status'], 'pass')
                self.assertTrue(result.stderr.startswith('test-focus: JVM: babashka failed ('), result)
                self.assertIn(reason, result.stderr)
                events = [json.loads(line) for line in dropped.read_text().splitlines()]
                self.assertEqual([event['ns'] for event in events], ['alpha', 'beta'])
                for event in events:
                    self.assertEqual(event['env_key'], self.census['env_key'])
                    self.assertEqual(event['reason'], 'bb-fallback')
                    self.assertEqual(event['cause'], cause)
                    self.assertIn(reason, event['detail'])
                for ns in ('alpha', 'beta'):
                    self.assert_jvm(self.route(f'{ns}/passes'), f'{ns}: dropped')
                if reason == 'broken':
                    self.verify('alpha', 'beta', at=NEW)
                    self.assert_jvm(self.route('beta/passes'), 'babashka failed')

    @unittest.skipUnless(NATIVE_BB, 'requires bb')
    def test_earlier_error_then_crash(self):
        self.native_census()
        self.verify('alpha', 'beta')
        # The crash exit code confirms that the earlier error ran.
        marker = self.root / 'runtime-error-ran'
        alpha = self.root / 'test/alpha.clj'
        alpha.write_text(alpha.read_text().replace(
            '(throw (ex-info "runtime error"',
            '(spit "runtime-error-ran" "yes") (throw (ex-info "runtime error"'))
        beta = self.root / 'test/beta.clj'
        beta.write_text(beta.read_text().replace(
            '(System/exit 1)', '(System/exit (if (.exists (java.io.File. "runtime-error-ran")) 17 18))'))
        names = ['alpha/runtime-error', 'beta/crash']
        dropped = self.cache / 'dropped.jsonl'
        for status, code in (('fail', 1), ('pass', 0)):
            with self.subTest(status=status):
                marker.unlink(missing_ok=True)
                self.jvm_receipt(names, status=status, code=code)
                result = self.invoke(self.focus, '--root', '.', '--runtime', 'auto', *names)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn('without a result (exit 17)', result.stderr)
                self.assertEqual(marker.read_text(), 'yes')
                if code:
                    self.assertFalse(dropped.exists())
                else:
                    events = [json.loads(line) for line in dropped.read_text().splitlines()]
                    self.assertEqual([(e['ns'], e['reason'], e['cause']) for e in events],
                                     [('alpha', 'bb-fallback', 'crash'), ('beta', 'bb-fallback', 'crash')])

    @unittest.skipUnless(NATIVE_BB, 'requires bb')
    def test_single_namespace_runtime_error(self):
        self.native_census()
        self.verify('alpha')
        names = ['alpha/runtime-error']
        self.jvm_receipt(names)
        result = self.invoke(self.focus, '--root', '.', '--runtime', 'auto', *names)
        self.assertEqual(result.returncode, 0, result.stderr)
        event = json.loads((self.cache / 'dropped.jsonl').read_text())
        self.assertEqual((event['ns'], event['reason'], event['cause']), ('alpha', 'bb-fallback', 'run'))
        self.assertIn('runtime error', event['detail'])

    @unittest.skipUnless(NATIVE_BB, 'requires bb')
    def test_fallback_drops_nothing_without_jvm_execution(self):
        self.native_census()
        self.verify('alpha', 'beta')
        beta = self.root / 'test/beta.clj'
        original = beta.read_text()
        beta.write_text('(ns beta) (throw (ex-info "broken" {}))')
        names = ['alpha/passes', 'beta/passes']
        for stage, status, code, checks in (('reload', 'fail', 1, names),
                                            ('probe', 'unknown', 2, names),
                                            ('probe', 'pass', 0, ['alpha/passes'])):
            with self.subTest(stage=stage, status=status, checks=checks):
                self.jvm_receipt(checks, stage=stage, status=status, code=code)
                result = self.invoke(self.focus, '--root', '.', '--runtime', 'auto', *names)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn('babashka failed', result.stderr)
                self.assertFalse((self.cache / 'dropped.jsonl').exists())

        beta.write_text(original)
        with beta.open('a') as file:
            file.write('(clojure.test/use-fixtures :once (fn [run] (run) (throw (ex-info "teardown error" {}))))')
        self.jvm_receipt(names, status='fail', code=1, errors=1)
        result = self.invoke(self.focus, '--root', '.', '--runtime', 'auto', *names)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('teardown error', result.stderr)
        self.assertEqual(json.loads(result.stdout)['counts'], {'tests': 2, 'error': 1})
        self.assertFalse((self.cache / 'dropped.jsonl').exists())

    @unittest.skipUnless(NATIVE_BB, 'requires bb')
    def test_fallback_preserves_bb_test_verdict(self):
        self.native_census()
        self.verify('alpha')
        result = self.invoke(self.focus, '--root', '.', '--runtime', 'auto', 'alpha/red')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)['runtime'], 'bb')
        self.assertFalse((self.cache / 'dropped.jsonl').exists())
        self.assertNotIn(' status', (self.root / 'calls').read_text())

        (self.root / 'test/empty.clj').write_text('(ns empty)')
        self.verify('alpha', 'empty')
        names = ['alpha/passes', 'empty']
        self.jvm_receipt(names, status='unknown', code=2)
        result = self.invoke(self.focus, '--root', '.', '--runtime', 'auto', *names)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('No tests ran for: empty', result.stderr)
        dropped = self.cache / 'dropped.jsonl'
        self.assertFalse(dropped.exists())
        self.jvm_receipt(names)
        result = self.invoke(self.focus, '--root', '.', '--runtime', 'auto', *names)
        self.assertEqual(result.returncode, 0, result.stderr)
        events = [json.loads(line) for line in dropped.read_text().splitlines()]
        self.assertEqual([(e['ns'], e['cause']) for e in events],
                         [('alpha', 'selected-tests-not-executed'), ('empty', 'selected-tests-not-executed')])
