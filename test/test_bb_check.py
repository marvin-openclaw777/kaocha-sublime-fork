import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from stats_test_support import isolate_stats as setUpModule

# INTENT-TEST: LOOP-BB-AUTHORITY-039
BIN = Path(__file__).resolve().parents[1] / 'bin'
RECEIPT_KEYS = {
    'schema', 'root', 'status', 'counts', 'failures', 'failures-omitted', 'checks',
    'wall_s', 'verification_complete', 'proof_pending', 'runtime', 'authority', 'bb_version', 'env_key',
}


class BbCheckTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('bb'), 'requires bb')
    def test_explicit_classpath(self):
        for case, code in [('one', 0), ('red', 1), ('crash', 2)]:
            check = self.run_tool(BIN / 'bb-test', '-cp', '.', 'demo-test/' + case)
            self.assertEqual(code, check.returncode, check.stderr)
            self.assertFalse(json.loads(check.stdout)['authority'])
            self.assertEqual('jvm evidence\n', self.latest.read_text())

    # INTENT-TEST: LOOP-BB-EXIT-063
    @unittest.skipUnless(shutil.which('bb'), 'requires bb')
    def test_worker_exit(self):
        with (self.root / 'demo_test.clj').open('a') as source:
            source.write('(deftest joined (is true) (doto (Thread. (fn [] (is false))) .start .join))')
        result = self.root / 'receipt.json'
        for target, code, status in [('demo-test/red', 1, 'fail'), ('demo-test/one', 0, 'pass'),
                                     ('missing-ns', 2, 'unknown'), ('demo-test/joined', 1, 'fail')]:
            with self.subTest(target=target):
                result.unlink(missing_ok=True)
                done = self.run_tool('bb', '--classpath', os.pathsep.join([str(BIN.parent / 'bb'), '.']),
                                     '-m', 'kaocha-sublime-bb.runner', '--result-file', str(result), target)
                receipt = json.loads(result.read_text())
                self.assertEqual((code, status), (done.returncode, receipt['status']), done.stderr)
                if target.endswith('/joined'):
                    self.assertEqual(1, receipt['counts']['fail'])
                    self.assertEqual('demo-test/joined', receipt['failures'][0]['test'])

    def test_conflicting_exit(self):
        import sys
        with patch.object(sys, 'path', [str(BIN), *sys.path]):
            import sublime_bb
        for status, code in [('fail', 0), ('pass', 1), ('pass', 0)]:
            program = f'import sys;open(sys.argv[2],"w").write(\'{json.dumps({"status": status})}\');sys.exit({code})'
            with self.assertRaises(sublime_bb.CensusError):
                sublime_bb.run_check([sys.executable, '-c', program], self.root, [], 5, subprocess.DEVNULL)

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.cache = self.root / '.dev-loop/bb'
        self.cache.mkdir(parents=True)
        self.latest = self.cache.parent / 'last-result.json'
        self.latest.write_text('jvm evidence\n')
        (self.root / 'deps.edn').write_text('{}')
        (self.root / 'demo_test.clj').write_text('''(ns demo-test (:require [clojure.test :refer [deftest is testing use-fixtures]]))
(def calls (atom 0))
(use-fixtures :once (fn [run] (swap! calls inc) (run)))
(deftest one (is (= 1 @calls)))
(deftest two (is (= 1 @calls)))
(deftest empty-test)
(deftest red (testing "context" (is (= 1 2) "different")))
(deftest error-test (throw (ex-info "uncaught" {})))
(deftest crash (println "fake receipt marker") (System/exit 0))
(deftest sleeping (Thread/sleep 10000))
(defn not-a-test [])
''')

    def run_tool(self, tool, *args, env=None):
        return subprocess.run([str(tool), *args], cwd=self.root, env=env,
                              text=True, capture_output=True, timeout=15)

    # INTENT-TEST: LOOP-BB-STATS-ISOLATION-052
    def test_suite_check_uses_isolated_state(self):
        default_home = self.root / 'home'
        default_path = default_home / '.local/state/kaocha-sublime/stats.jsonl'
        default_path.parent.mkdir(parents=True)
        default_path.write_text('existing stats\n')
        with patch.dict(os.environ, HOME=str(default_home)):
            check = self.run_tool(BIN / 'sublime-loop', '--root', '.', 'check', 'demo-test')
        self.assertEqual(2, check.returncode, check.stderr)
        self.assertEqual('existing stats\n', default_path.read_text())
        isolated_log = Path(os.environ['KAOCHA_SUBLIME_STATE_DIR']) / 'stats.jsonl'
        last = json.loads(isolated_log.read_text().splitlines()[-1])
        self.assertEqual(str(self.root.resolve()), last['root'])
        self.assertEqual(['demo-test'], last['targets'])

    def native_census(self, *entries):
        output = subprocess.check_output(['bb', '--version'], text=True)
        (self.root / '.bb-version').write_text(output.strip().split(' v')[1] + '\n')
        classpath = self.root / 'classpath.txt'
        classpath.write_text(os.pathsep.join(map(str, entries or (self.root,))))
        done = self.run_tool(BIN / 'sublime-loop', 'bb-census', '--classpath-file', str(classpath))
        self.assertEqual(done.returncode, 0, done.stderr)

    def check(self, *names, code=0, options=()):
        done = self.run_tool(BIN / 'test-focus', '--runtime', 'bb', *options, *names)
        self.assertEqual(done.returncode, code, done.stderr)
        self.assertTrue(done.stderr, done.stdout)
        self.assertRegex(done.stderr.splitlines()[0], r'^test-focus: babashka [0-9.]+ s \(not authoritative: the JVM decides merges\)$')
        receipt = json.loads(done.stdout)
        self.assertTrue(RECEIPT_KEYS <= receipt.keys(), receipt)
        self.assertEqual(receipt['runtime'], 'bb')
        self.assertIs(receipt['authority'], False)
        self.assertIs(receipt['verification_complete'], False)
        self.assertEqual(json.loads((self.cache / 'last-result.json').read_text()), receipt)
        self.assertEqual(self.latest.read_text(), 'jvm evidence\n')
        self.assertFalse((self.cache.parent / 'session.json').exists())
        return receipt, done.stderr

    @unittest.skipUnless(shutil.which('bb'), 'requires bb')
    def test_native_bb_receipts_and_banner(self):
        (self.root / 'green_test.clj').write_text('''(ns green-test (:require [clojure.test :refer [deftest is]]))
(println "load noise")
(deftest works (is (= 1 1)))
''')
        self.native_census()
        green, stderr = self.check('green-test')
        self.assertEqual(green['counts'], dict(tests=1, assertions=1, pending=0, fail=0, error=0, **{'pass': 1}))
        self.assertEqual(green['tests'], ['green-test/works'])
        self.assertIn('load noise', stderr)
        red, stderr = self.check('demo-test/red,demo-test/error-test', code=1)
        self.assertEqual(red['counts'], dict(tests=2, assertions=2, pending=0, fail=1, error=1, **{'pass': 0}))
        failure = red['failures'][0]
        self.assertEqual(failure['test'], 'demo-test/red')
        self.assertEqual(failure['at'], 'demo_test.clj:7')
        self.assertEqual(failure['file'], 'demo_test.clj')
        self.assertEqual(failure['line'], 7)
        self.assertEqual(failure['expected'], '(= 1 2)')
        self.assertEqual(failure['actual'], '(not (= 1 2))')
        self.assertEqual(failure['context'], 'context')
        self.assertIn('expected: (= 1 2)', stderr)

        with self.subTest(root='symlink'):
            aliases = tempfile.TemporaryDirectory()
            self.addCleanup(aliases.cleanup)
            alias = Path(aliases.name) / 'project'
            alias.symlink_to(self.root, target_is_directory=True)
            # Load through the alias while retaining a canonical entry for discovery.
            self.native_census(alias, self.root.resolve())
            red, _ = self.check('demo-test/red', code=1, options=('--root', str(alias)))
            self.assertEqual(red['failures'][0]['at'], 'demo_test.clj:7')
            self.assertEqual(red['failures'][0]['file'], 'demo_test.clj')

    @unittest.skipUnless(shutil.which('bb'), 'requires bb')
    def test_native_bb_focus_and_fixtures(self):
        (self.root / 'empty_test.clj').write_text('(ns empty-test)')
        (self.root / 'green_test.clj').write_text(
            '(ns green-test (:require [clojure.test :refer [deftest is]])) (deftest works (is true))')
        for fixture in ('once', 'each'):
            (self.root / f'skipped_{fixture}_test.clj').write_text(
                f"""(ns skipped-{fixture}-test
                       (:require [clojure.test :refer [deftest is use-fixtures]]))
                     (use-fixtures :{fixture} (fn [_] nil))
                     (deftest skipped (is false))""")
        self.native_census()
        passed, _ = self.check('demo-test/one', 'demo-test/two', 'demo-test/one')
        self.assertEqual(passed['status'], 'pass')
        self.assertEqual(passed['counts']['tests'], 2)
        for fixture in ('once', 'each'):
            namespace = f'skipped-{fixture}-test'
            test_var = f'{namespace}/skipped'
            for targets, ran in (((namespace,), 0), ((namespace, 'green-test'), 1),
                                 ((test_var, 'green-test'), 1)):
                with self.subTest(fixture=fixture, targets=targets):
                    skipped, _ = self.check(*targets, code=2)
                    self.assertEqual((skipped['status'], skipped['stage'], skipped.get('cause')),
                                     ('unknown', 'run', 'selected-tests-not-executed'))
                    self.assertIn(test_var, skipped['error'])
                    self.assertEqual(skipped['counts']['tests'], ran)
                    self.assertEqual(skipped['counts']['assertions'], ran)
        mixed, _ = self.check('green-test', 'empty-test', code=2)
        self.assertEqual((mixed['status'], mixed['stage'], mixed.get('cause')),
                         ('unknown', 'run', 'selected-tests-not-executed'))
        self.assertIn('empty-test', mixed['error'])
        self.assertEqual(mixed['counts']['tests'], 1)
        self.assertEqual(mixed['counts']['assertions'], 1)
        no_tests, _ = self.check('empty-test', code=2)
        self.assertEqual(no_tests['status'], 'unknown')
        self.assertIn('empty-test', no_tests['error'])
        red, _ = self.check('empty-test', 'demo-test/red', code=1)
        self.assertEqual(red['status'], 'fail')
        self.assertIn('empty-test', red['error'])
        for target in ('demo-test/red', 'demo-test/error-test'):
            with self.subTest(target=target):
                failure, _ = self.check('skipped-once-test', target, code=1)
                self.assertEqual((failure['status'], failure['stage']), ('fail', 'run'))
                self.assertNotIn('cause', failure)
        for target in ('demo-test/missing', 'demo-test/not-a-test'):
            unknown_var, _ = self.check('green-test', target, code=1)
            self.assertEqual((unknown_var['status'], unknown_var['stage']), ('fail', 'focus'))
            self.assertEqual(unknown_var['error'], 'no such test var: ' + target)
        empty, _ = self.check('demo-test/empty-test', code=1)
        self.assertEqual(empty['counts']['fail'], 1)
        self.assertEqual(empty['failures'][0]['message'], 'Test ran without assertions. Did you forget an (is ...)?')

    @unittest.skipUnless(shutil.which('bb'), 'requires bb')
    def test_native_bb_runner_failures(self):
        self.native_census()
        crash, stderr = self.check('demo-test/crash', code=2)
        self.assertEqual((crash['status'], crash['stage']), ('unknown', 'run'))
        self.assertIn('fake receipt marker', stderr)
        self.assertIn('without a result', crash['error'])
        (self.root / 'demo_test.clj').write_text('(ns demo-test) (throw (ex-info "broken" {}))')
        load, _ = self.check('demo-test', code=2)
        self.assertEqual((load['status'], load['stage']), ('unknown', 'load'))
        self.assertIn('broken', load['error'])

    @unittest.skipUnless(shutil.which('bb'), 'requires bb')
    def test_bb_candidate_and_timeout_refusals(self):
        (self.root / 'jvm_only.clj').write_text('(ns jvm-only (:import [java.awt.image BufferedImage]))')
        self.native_census()
        denied, _ = self.check('jvm-only', code=2)
        self.assertIn('java-class', denied['error'])
        for flags, flag in ((('--repeat', '1'), '--repeat'), (('--perf',), '--perf'),
                            (('--repair-stale',), '--repair-stale'), (('--fail-on-leak',), '--fail-on-leak'),
                            (('--env', 'KEY=value'), '--env')):
            with self.subTest(flag=flag):
                route = self.run_tool(BIN / 'sublime-loop', 'bb-check', '--root', '.', '--runtime', 'bb',
                                      *flags, 'demo-test')
                self.assertEqual((route.returncode, route.stdout, route.stderr),
                                 (75, '', f'test-focus: JVM: {flag}\n'))
        direct = self.run_tool(BIN / 'sublime-loop', '--root', '.', 'bb-check', '--runtime=bb', 'demo-test/one')
        self.assertEqual(direct.returncode, 0, direct.stdout + direct.stderr)
        self.assertEqual(json.loads(direct.stdout)['counts']['assertions'], 1)
        timeout, _ = self.check('demo-test/sleeping', code=2, options=('--timeout', '0.2'))
        self.assertEqual(timeout['cause'], 'timeout')

    def test_bb_jvm_routing(self):
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        focus = bin_dir / 'test-focus'
        shutil.copy2(BIN / 'test-focus', focus)
        loop = bin_dir / 'sublime-loop'
        loop.write_text('''#!/usr/bin/env bash
echo "$*" >> calls
case " $* " in
  *' bb-check '*) echo "test-focus: JVM: --perf" >&2; exit 75 ;;
  *' status '*) echo '{"status": "ready"}' ;;
  *' check '*) echo '{"status": "pass"}' ;;
  *) exit 3 ;;
esac
''')
        loop.chmod(0o755)
        implicit = self.run_tool(focus, '--root', '.', 'demo-test')
        explicit = self.run_tool(focus, '--root', '.', '--runtime', 'jvm', 'demo-test')
        self.assertEqual((implicit.returncode, implicit.stdout, implicit.stderr),
                         (explicit.returncode, explicit.stdout, explicit.stderr))
        calls = self.root / 'calls'
        self.assertNotIn('bb-check', calls.read_text())
        calls.unlink()
        routed = self.run_tool(focus, '--root', '.', '--runtime', 'bb', '--perf')
        self.assertEqual(routed.returncode, 0, routed.stderr)
        self.assertEqual(routed.stderr.splitlines()[0], 'test-focus: JVM: --perf')
        self.assertIn('bb-check', calls.read_text().splitlines()[0])
        self.assertEqual(routed.stdout, implicit.stdout)
