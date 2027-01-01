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

    # INTENT-TEST: LOOP-VANISHED-081
    def test_deleted_namespace(self):
        library = self.write('src/price.clj', '(ns price) (def amount 9)')
        unused = self.write('src/unused.clj', '(ns unused)')
        self.write('test/shop_test.clj', '''(ns shop-test
          (:require [price] [clojure.test :refer [is deftest]]))
          (deftest amount (is (= 9 price/amount)))''')
        self.start()
        warm = self.focus(0, 'shop-test')['generation']
        unused.unlink()
        self.assertEqual(warm, self.focus(0, 'shop-test')['generation'])
        library.unlink()
        lost = self.focus(2, 'shop-test')
        self.assertEqual('unknown', lost['status'])
        self.assertEqual(['price'], lost['missing-namespaces'])
        self.assertEqual(warm, lost['generation'])
        cold = self.focus(1, 'shop-test')
        self.assertNotEqual(warm, cold['generation'])
        self.assertIn('price', cold['error'])
        library.write_text('(ns price) (def amount 9)')
        self.focus(0, 'shop-test')

    # INTENT-TEST: LOOP-VANISHED-081
    def test_renamed_lazy_namespace(self):
        lib = self.write('src/early.clj', '(ns early) (def value 1)')
        caller = self.write('test/use_test.clj', '''(ns use-test (:require [clojure.test :refer [is deftest]]))
          (deftest use-it (is (= 1 @(requiring-resolve 'early/value))))''')
        self.start()
        warm = self.focus(0, 'use-test')['generation']
        lib.rename(self.root / 'src/late.clj')
        self.write('src/late.clj', '(ns late) (def value 1)')
        refused = self.focus(2, 'use-test')
        self.assertEqual('missing-namespace', refused['stage'])
        self.assertEqual(['early'], refused['missing-namespaces'])
        self.assertFalse(refused['jvm-usable'])
        caller.write_text(caller.read_text().replace('early/value', 'late/value'))
        fresh = self.focus(0, 'use-test')
        self.assertNotEqual(warm, fresh['generation'])
        self.assertEqual(1, fresh['counts']['pass'])

    # INTENT-TEST: LOOP-VANISHED-081
    def test_deleted_before_first_check(self):
        self.write('deps.edn', (self.root/'deps.edn').read_text().replace('["test"]','["test" "dev"]'))
        self.write('dev/user.clj', '(ns user (:require [price]))')
        library = self.write('src/price.clj', '(ns price) (def amount 9)')
        self.write('test/shop_test.clj', """(ns shop-test
          (:require [price] [clojure.test :refer [is deftest]]))
          (deftest amount (is (= 9 price/amount)))""")
        self.start()
        library.unlink()
        self.assertEqual(['price'], self.focus(2, 'shop-test')['missing-namespaces'])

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

    # INTENT-TEST: LOOP-THROUGH-080
    def test_through_lazy(self):
        c = self.write('src/c.clj', '(ns c) (def v 1)')
        self.write('src/d.clj', '(ns d (:require [c])) (def v c/v)')
        self.write('test/c_test.clj', '''(ns c-test (:require [c] [clojure.test :refer [is deftest]]))
          (deftest seed (is (= 1 c/v)))''')
        self.write('test/d_test.clj', '''(ns d-test (:require [clojure.test :refer [is deftest]]))
          (deftest first-use (is (= 1 @(requiring-resolve 'd/v))))''')
        self.start()
        self.focus(0, 'c-test')
        c.write_text('(ns c) (def v 2)')
        red = self.focus(1, 'd-test')
        self.assertEqual(1, red['counts']['fail'])
        self.assertEqual(['c', 'd-test'], red['reload-targets'])
        c.write_text('(ns c) (def v 1)')
        self.focus(0, 'd-test')

    # INTENT-TEST: LOOP-THROUGH-080
    def test_lazy_graphs(self):
        """Compare a first visit via mixed edges with a clean JVM on the edited files."""
        import random
        rng = random.Random(4809)
        header = '(ns %s (:require [clojure.test :refer [is deftest]]))'
        seed = [header % 'seed-test', '(deftest load-some (is true)']
        check = [header % 'graph-test']
        edits = []
        for g in range(16):
            nodes = [f'g{g}.n{i}' for i in range(6)]
            edit = rng.choice(nodes[1:])
            scores = {}
            for i in reversed(range(len(nodes))):
                name = nodes[i]
                # Include a path through every node plus random shortcuts.
                deps = nodes[i+1:i+2] + [n for n in nodes[i+2:] if rng.randrange(3) == 0]
                static = {n for n in deps if rng.randrange(2)}
                imports = ' '.join(f'[{n}]' for n in sorted(static))
                decl = f' (:require {imports})' if static else ''
                calls = ' '.join(f'({n}/v)' if n in static else f"((requiring-resolve '{n}/v))"
                                 for n in deps)
                code = f'(ns {name}{decl}) (defn v [] (+ 1 {calls}))'
                path = self.write(f'src/g{g}/n{i}.clj', code)
                if name == edit:
                    edits.append((path, code.replace('(+ 1 ', '(+ 2 ')))
                if i and rng.randrange(2):
                    seed.append(f"(require '{name})")
                scores[name] = 1 + int(name == edit) + sum(scores[n] for n in deps)
            check.append(f"(deftest case{g} (is (= {scores[nodes[0]]} ((requiring-resolve '{nodes[0]}/v)))))")
        self.write('test/seed_test.clj', '\n'.join(seed) + ')')
        self.write('test/graph_test.clj', '\n'.join(check))
        self.start()
        self.focus(0, 'seed-test')
        for path, code in edits:
            path.write_text(code)
        warm = self.command(BIN / 'test-focus', '--root', str(self.root), 'graph-test')
        self.assertEqual(0, self.command(BIN / 'sublime-loop', '--root', str(self.root), 'down').returncode)
        self.start()
        cold = self.focus(0, 'graph-test')
        self.assertEqual(16, cold['counts']['pass'])
        self.assertEqual(0, warm.returncode, warm.stderr)
        self.assertEqual(cold['counts'], json.loads(warm.stdout)['counts'])
