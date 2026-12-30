"""Native tests for the project's Kaocha configuration via test-focus."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


BIN = Path(__file__).resolve().parents[1] / 'bin'


@unittest.skipUnless(os.environ.get('KAOCHA_SUBLIME_NATIVE_CLOJURE') == '1'
                     and all(shutil.which(tool) for tool in ('clojure', 'clj-nrepl-eval')),
                     'requires opt-in native Clojure CLI and clj-nrepl-eval')
class ConfiguredProbeTest(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='ks-configured-')))
        self.root = scratch / 'project'
        self.root.mkdir()
        self.env = dict(os.environ, KAOCHA_SUBLIME_STATE_DIR=str(scratch / 'stats'))
        self.write('deps.edn', '''{:aliases {:test {
          :extra-paths ["test"]
          :extra-deps {lambdaisland/kaocha {:mvn/version "1.91.1392"}}
          :main-opts ["-m" "kaocha.runner"]}}}''')

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def sample(self, path, ns):
        self.write(path, f'''(ns {ns} (:require [clojure.test :refer [deftest is]]))
          (deftest ^:eligible selected (is (= 1 1)))
          (deftest ^:excluded excluded (is (= 2 2)))''')

    def command(self, *args):
        return subprocess.run(args, cwd=self.root, env=self.env,
                              capture_output=True, text=True, timeout=180)

    def start(self):
        self.addCleanup(self.command, BIN / 'sublime-loop', '--root', str(self.root), 'down')
        result = self.command(BIN / 'warm-jvm', '--root', str(self.root), '--aliases', ':test')
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def focus(self, code, *targets):
        result = self.command(BIN / 'test-focus', '--root', str(self.root), *targets)
        self.assertEqual(code, result.returncode, result.stdout + result.stderr)
        return json.loads(result.stdout)

    # INTENT-TEST: LOOP-KAOCHA-SELECTION-057
    def test_native_configured_suite_selection(self):
        unit = 'test/a/ns.clj'
        self.sample(unit, 'a.ns')
        with (self.root / unit).open('a') as source:
            source.write('\n(deftest ^:unit-only unit-only (is true))')
        self.sample('test/b/ns.clj', 'b.ns')
        self.sample('outside/c/ns.clj', 'c.ns')
        self.write('tests.edn', r'''#kaocha/v1
          {:tests [{:id :unit :ns-patterns ["^a[.]ns$"]}
                   {:id :fast :ns-patterns ["^b[.]ns$"] :skip-meta [:excluded]}
                   {:id :another :ns-patterns ["^b[.]ns$"] :focus-meta [:eligible]}
                   {:id :absent :test-paths ["outside"] :ns-patterns ["^b[.]ns$"]}
                   {:id :metadata-reject :ns-patterns ["^b[.]ns$"] :focus-meta [:unit-only]}
                   {:id :skipped :ns-patterns ["^b[.]ns$"] :skip [b.ns]}
                   {:id :different-focus :ns-patterns ["^b[.]ns$"] :focus [b.ns/excluded]
                    :skip-meta [:excluded]}]}''')
        self.start()

        receipt = self.focus(0, 'b.ns')
        self.assertEqual(2, receipt['counts']['tests'], receipt)
        self.assertEqual(['another', 'fast'], receipt['probe-target-suites']['b.ns'])
        self.assertEqual(['absent', 'different-focus', 'metadata-reject', 'skipped', 'unit'],
                         receipt['probe-skipped-suites'])
        self.assertIn(':skip-suites [:absent :different-focus :metadata-reject :skipped :unit]',
                      Path(receipt['path']).read_text())

        receipt = self.focus(2, 'b.ns/selected', 'b.ns/excluded', 'missing.ns')
        self.assertEqual('unknown', receipt['status'])
        self.assertIn('b.ns/excluded', receipt['error'])
        self.assertIn('missing.ns', receipt['error'])
        self.assertEqual(2, receipt['counts']['tests'], receipt)
        self.assertEqual(['another', 'fast'], receipt['probe-target-suites']['b.ns/selected'])
        self.assertEqual([], receipt['probe-target-suites']['b.ns/excluded'])
        self.assertEqual([], receipt['probe-target-suites']['missing.ns'])

        receipt = self.focus(2, 'b.ns/excluded')
        self.assertIn('b.ns/excluded', receipt['error'])
        self.assertEqual([], receipt['probe-target-suites']['b.ns/excluded'])

    # INTENT-TEST: LOOP-KAOCHA-HOOKS-058
    def test_native_configured_hooks(self):
        self.sample('test/hook_test.clj', 'hook-test')
        self.write('test/project_hooks.clj', '''
          (ns project-hooks (:require [clojure.java.io :as io]))
          (defn record! [phase testable]
            (when (= :hook-test/selected (:kaocha.testable/id testable))
              (spit "hook.log" (str phase "\\n") :append true)
              (when (.exists (io/file (str "throw-" phase)))
                (throw (ex-info (str phase " hook threw") {:reason :project-guard}))))
            testable)
          (defn before [testable _] (record! "before" testable))
          (defn after [testable _] (record! "after" testable))''')
        self.write('tests.edn', '''#kaocha/v1
          {:tests [{:id :unit}]
           :plugins ^:replace [:kaocha.plugin/hooks]
           :kaocha.hooks/pre-test [project-hooks/before]
           :kaocha.hooks/post-test [project-hooks/after]}''')
        self.start()
        log = self.root / 'hook.log'
        target = 'hook-test/selected'

        for phase, code, evidence in [(None, 0, 'before\nafter\n'),
                                      ('before', 1, 'before\n'),
                                      ('after', 1, 'before\nafter\n'),
                                      (None, 0, 'before\nafter\n')]:
            with self.subTest(phase=phase):
                trigger = self.write(f'throw-{phase}', '') if phase else None
                try:
                    cold = self.command('clojure', '-M:test', '--plugin', 'kaocha.plugin/filter',
                                        '--focus', target)
                    self.assertEqual(code, cold.returncode, cold.stdout + cold.stderr)
                    self.assertEqual(evidence, log.read_text())
                    log.unlink()

                    warm = self.focus(code, target)
                    self.assertEqual('fail' if phase else 'pass', warm['status'])
                    self.assertEqual(evidence, log.read_text())
                    if phase:
                        self.assertIn(f'{phase} hook threw', warm['error'])
                finally:
                    log.unlink(missing_ok=True)
                    if trigger:
                        trigger.unlink()

    # INTENT-TEST: LOOP-LAZY-070
    def test_lazy_links(self):
        self.write('src/dormant.clj', '(ns dormant) (spit "unwanted" "loaded")')
        self.write('src/optional.clj', '(ns optional (:require [missing.plugin]))')
        value = self.write('src/live.clj', '(ns live) (def value 1)')
        self.write('test/lazy_test.clj', '''(ns lazy-test (:require [clojure.test :refer [deftest is]]))
          (defn unused [] (require 'dormant))
          (deftest example
            (is (= :fallback (try (requiring-resolve 'optional/x)
                                 (catch Throwable _ :fallback))))
            (is (= 1 @(requiring-resolve 'live/value))))''')
        self.start()
        first = self.focus(0, 'lazy-test')
        self.assertNotIn('live', first['reload-targets'])
        value.write_text('(ns live) (def value 2)')
        red = self.focus(1, 'lazy-test')
        self.assertEqual('probe', red['stage'])
        self.assertEqual(1, red['counts']['fail'], red.get('failures'))
        self.assertIn('live', red['reload-targets'])
        value.write_text('(ns live) (def value 1)')
        self.focus(0, 'lazy-test')
        self.assertFalse((self.root / 'unwanted').exists())
