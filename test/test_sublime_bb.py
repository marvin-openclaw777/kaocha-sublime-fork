"""Executable examples for the bb census contract."""
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

SCRIPT = Path(__file__).resolve().parent.parent / 'bin' / 'sublime-loop'
sys.path.insert(0, str(SCRIPT.parent))
SPEC = importlib.util.spec_from_file_location('sublime_bb', SCRIPT.with_name('sublime_bb.py'))
bb = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bb)


# INTENT-TEST: LOOP-BB-CENSUS-040
class PythonCompatibilityTest(unittest.TestCase):
    def test_bin_sources_avoid_python_311_only_apis(self):
        unsupported = re.compile(
            r'\b(?:hashlib\s*\.\s*file_digest|tomllib|ExceptionGroup|'
            r'datetime\s*\.\s*UTC|typing\s*\.\s*Self)\b|\bexcept[ \t]*\*'
        )
        violations = []
        for path in sorted(SCRIPT.parent.rglob('*')):
            if not path.is_file() or '__pycache__' in path.parts:
                continue
            for number, line in enumerate(path.read_text(errors='replace').splitlines(), 1):
                for match in unsupported.finditer(line):
                    violations.append(f'bin/{path.relative_to(SCRIPT.parent)}:{number}: {match[0]}')
        self.assertFalse(violations, '\n' + '\n'.join(violations))


class CensusTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / 'project'
        self.root.mkdir()
        (self.root / 'deps.edn').write_text('{:paths ["src"] :aliases {:test {:extra-paths ["test"]}}}')
        self.pathfile = self.base / 'classpath'
        self.pathfile.write_text('test:src\n')

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def call(self, *args, classpath=True, env=None, root=None):
        options = ['--classpath-file', self.pathfile] if classpath else []
        return subprocess.run([SCRIPT, 'bb-census', '--root', root if root is not None else self.root, *options, *args],
                              env=env, cwd=self.base, text=True, capture_output=True, timeout=45)

    def test_first_causes(self):
        # Message and Location lines captured from bb 1.13.224. Project path normalized.
        prefix = '----- Error --------------------------------------------------------------------\n'
        examples = [
            ('Unable to resolve symbol: definterface', 'fixture/in_jar.clj:1:21', 'jvm-only-library'),
            ('Unable to resolve symbol: definterface', 'failure.clj:1:1', 'class-defining-form'),
            ('defrecord/deftype currently only support protocol implementations, found: java.io.Closeable',
             'failure.clj:1:1', 'class-defining-form'),
            ('No matching clause: ["java.lang.Exception" #{}]', 'NO_SOURCE_PATH:1:1', 'class-defining-form'),
            ('Unable to resolve classname: java.awt.image.BufferedImage', 'failure.clj:1:1', 'java-class'),
            ('Could not locate next/jdbc.bb, next/jdbc.clj or next/jdbc.cljc on classpath.',
             'failure.clj:1:1', 'missing-namespace'),
            ('Unable to resolve symbol: unknown-macro', 'failure.clj:1:1', 'unresolved-symbol'),
            ('boom', 'failure.clj:1:1', 'other'),
        ]
        for message, location, expected in examples:
            with self.subTest(message=message, location=location):
                err = f'{prefix}Message:  {message}\nLocation: {location}\n\n----- Context ---\n'
                origin = lambda file: 'fixture.jar' if file == 'fixture/in_jar.clj' else None
                cause, detail = bb.first_cause(err, origin)
                self.assertEqual(expected, cause)
                self.assertIn(message, detail)
                self.assertIn(location, detail)
                if cause == 'jvm-only-library':
                    self.assertIn('fixture.jar', detail)
        self.assertEqual(('timeout', 'Load exceeded 30 seconds'), bb.first_cause('', lambda _: None, True))

    @unittest.skipUnless(shutil.which('bb'), 'bb is required')
    def test_namespace_reader(self):
        sources = {
            'metadata.clj': '(ns ^{:config {:enabled true}} metadata)',
            'conditional.cljc': '#?(:clj (ns conditional) :cljs (ns conditional))',
            'feature.bb': '#?(:bb (ns feature) :clj (ns wrong))',
            'discard.clj': '#_(ns wrong) (ns discard)',
            'commented.clj': '(comment (ns wrong)) (ns commented)',
            'tagged.clj': ':user/eof #custom/tag {:x 1} (ns tagged)',
            'unreadable.clj': '(ns',
            'read_eval.clj': '#=(spit "read-eval-ran" "bad") (ns read-eval)',
            'no_ns.clj': '; (ns wrong)\n(comment (ns wrong))',
        }
        for filename, source in sources.items():
            self.write('src/' + filename, source)
        done = self.call()
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        receipt = json.loads(done.stdout)
        rows = json.loads(Path(receipt['cache_path']).read_text())['namespaces']
        by_file = {Path(row['file']).name: row for row in rows}
        self.assertEqual(set(sources), set(by_file))
        for namespace, suffix in [('metadata', '.clj'), ('conditional', '.cljc'), ('feature', '.bb'),
                                  ('discard', '.clj'), ('commented', '.clj'), ('tagged', '.clj')]:
            self.assertEqual(namespace, by_file[namespace + suffix]['ns'])
        for filename, cause in [('unreadable.clj', 'unreadable'), ('read_eval.clj', 'unreadable'),
                                ('no_ns.clj', 'no-ns')]:
            row = by_file[filename]
            self.assertIsNone(row['ns'])
            self.assertFalse(row['loads'])
            self.assertTrue(row['tests_estimated'])
            self.assertEqual(cause, row['cause'])
            self.assertTrue(row['detail'])
        self.assertFalse((self.root / 'read-eval-ran').exists())

    def test_cache_keys(self):
        args = [b'{:paths ["test"]}', ':test', '1.13.224', 'test:src', 1]
        env_key = bb.digest(*args)
        for i, changed in enumerate([b'{}', ':dev', '1.13.219', 'src:test', 2]):
            self.assertNotEqual(env_key, bb.digest(*args[:i], changed, *args[i + 1:]))
        source = self.write('src/core.clj', '(ns core)')
        outside = self.base / 'external'
        outside.mkdir()
        extra = outside / 'local.bb'
        extra.write_text('(ns local)')
        cache = self.root / '.dev-loop/bb'
        cache.mkdir(parents=True)
        (cache / 'empty-bb.edn').write_text('{}')
        sources, errors = bb.source_files([self.root, outside], cache=cache)
        self.assertEqual([], errors)
        paths = sources.paths_by_root[self.root] + sources.paths_by_root[outside]
        census = bb.census_key(env_key, paths)
        self.assertNotIn(cache / 'empty-bb.edn', paths)
        self.assertEqual(census, bb.census_key(env_key, list(reversed(paths))))
        self.assertNotEqual(census, bb.census_key('different-env', paths))
        os.utime(source)
        self.assertEqual(census, bb.census_key(env_key, paths))
        for changed_path in [source, extra]:
            changed_path.write_text('(ns changed)')
            new_key = bb.census_key(env_key, paths)
            self.assertNotEqual(census, new_key)
            self.assertEqual(env_key, bb.digest(*args))
            census = new_key
        self.assertNotEqual(census, bb.census_key(env_key, [source]))
        jar = self.write('dependency.jar', 'old')
        before = jar.stat()
        with_jar = bb.census_key(env_key, paths, [jar])
        self.assertNotEqual(census, with_jar)
        jar.write_text('new')
        os.utime(jar, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
        self.assertEqual(before.st_size, jar.stat().st_size)
        self.assertNotEqual(with_jar, bb.census_key(env_key, paths, [jar]))

    @unittest.skipUnless(shutil.which('bb'), 'bb is required')
    def test_symlinked_source_directory(self):
        target = self.write('shared/core.clj', '(ns linked.core)')
        (self.root / 'src').mkdir()
        (self.root / 'src/linked').symlink_to(target.parent, target_is_directory=True)
        linked_file = self.root / 'src/alias.clj'
        linked_file.symlink_to(self.write('shared/alias-source', '(ns alias)'))

        cold = self.call()
        self.assertEqual(0, cold.returncode, cold.stdout + cold.stderr)
        receipt = json.loads(cold.stdout)
        cache = Path(receipt['cache_path'])
        rows = json.loads(cache.read_text())['namespaces']
        self.assertEqual({'alias': 'src/alias.clj', 'linked.core': 'src/linked/core.clj'},
                         {row['ns']: row['file'] for row in rows if row['loads']})
        self.assertTrue(json.loads(self.call().stdout)['cached'])
        target.write_text('(ns linked.core) :edited')
        self.assertFalse(json.loads(self.call().stdout)['cached'])
        linked_file.write_text('(ns alias) :edited')
        self.assertFalse(json.loads(self.call().stdout)['cached'])

    @unittest.skipUnless(shutil.which('bb'), 'bb is required')
    def test_symlinked_classpath_roots(self):
        outside = self.base / 'external'
        outside.mkdir()
        source = outside / 'core.clj'
        source.write_text('(ns core)')
        src = self.root / 'src'
        src.symlink_to(outside, target_is_directory=True)
        other = self.write('other/core.clj', '(ns core)')
        for entries, expected in (
            ([outside, src], 'src/core.clj'),
            ([src, outside], 'src/core.clj'),
            ([outside, other.parent, src], 'other/core.clj'),
            ([outside, src, other.parent], 'src/core.clj'),
        ):
            with self.subTest(entries=entries):
                self.pathfile.write_text(os.pathsep.join(map(str, entries)))
                done = self.call()
                self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                receipt = json.loads(done.stdout)
                self.assertEqual('ok', receipt['status'])
                self.assertEqual(1, receipt['namespaces_loadable'])
                self.assertEqual(0, receipt['links_skipped'])
                census = json.loads(Path(receipt['cache_path']).read_text())
                self.assertEqual([('core', expected)], [(row['ns'], row['file']) for row in census['namespaces']])
                paths = [entry / source.name for entry in entries]
                self.assertEqual(bb.census_key(census['env_key'], paths), census['census_key'])

    @unittest.skipUnless(shutil.which('bb'), 'bb is required')
    def test_absolute_entry_through_a_link_to_the_project(self):
        # macOS: /var/folders is /private/var/folders, so a classpath written with the
        # unresolved path names project directories through a link.
        self.write('src/core.clj', '(ns core)')
        alias = self.base / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        self.pathfile.write_text(str(alias / 'src'))
        done = self.call()
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        receipt = json.loads(done.stdout)
        self.assertEqual(('ok', 1), (receipt['status'], receipt['namespaces_loadable']))
        census = json.loads(Path(receipt['cache_path']).read_text())
        self.assertEqual([('core', 'src/core.clj')], [(row['ns'], row['file']) for row in census['namespaces']])

    @unittest.skipUnless(shutil.which('bb'), 'bb is required')
    def test_symlink_cycle(self):
        self.write('src/core.clj', '(ns core)')
        src = self.root / 'src'
        (src / 'cycle').symlink_to(src, target_is_directory=True)
        for cached in (False, True):
            done = self.call()
            self.assertEqual(0, done.returncode, done.stdout + done.stderr)
            receipt = json.loads(done.stdout)
            self.assertEqual(1, receipt['namespaces_loadable'])
            self.assertGreaterEqual(receipt['links_skipped'], 1)
            self.assertEqual(cached, receipt['cached'])

    def assert_source_unreadable(self, path):
        done = self.call()
        self.assertEqual(2, done.returncode, done.stdout + done.stderr)
        receipt = json.loads(done.stdout)
        self.assertEqual('unknown', receipt['status'])
        self.assertEqual('source-unreadable', receipt['cause'])
        self.assertIn(str(path), receipt['error'])

    @unittest.skipUnless(shutil.which('bb') and os.geteuid() != 0, 'requires bb and non-root permissions')
    def test_unreadable_source_directory(self):
        source = self.write('src/private/core.clj', '(ns private.core)')
        warm = self.call()
        self.assertEqual(0, warm.returncode, warm.stdout + warm.stderr)
        cache = Path(json.loads(warm.stdout)['cache_path'])
        before = cache.read_bytes()
        source.parent.chmod(0)
        self.addCleanup(source.parent.chmod, 0o755)
        self.assert_source_unreadable(source.parent)
        self.assertEqual(before, cache.read_bytes())

    @unittest.skipUnless(shutil.which('bb') and os.geteuid() != 0, 'requires bb and non-root permissions')
    def test_unreadable_external_source(self):
        outside = self.base / 'external'
        outside.mkdir()
        source = outside / 'dependency.edn'
        source.write_text('{}')
        self.pathfile.write_text(f'src:{outside}\n')
        source.chmod(0)
        self.addCleanup(source.chmod, 0o644)
        self.assert_source_unreadable(source)
        self.assertFalse((self.root / '.dev-loop/bb/census.json').exists())

    # INTENT-TEST: LOOP-BB-DANGLING-WARN-051
    @unittest.skipUnless(shutil.which('bb'), 'bb is required')
    def test_dangling_source_links(self):
        self.write('src/core.clj', '(ns core)')
        # Like macOS /var, this project root reaches the files through a symlink.
        alias = self.base / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        self.pathfile.write_text(str(alias / 'src'))
        directory = self.root / 'src/datastar_kit'
        file = self.root / 'src/missing_file.clj'
        directory.symlink_to('../../datastar-helpers/src/datastar_kit', target_is_directory=True)
        file.symlink_to('../shared.clj')
        paths = ['src/datastar_kit', 'src/missing_file.clj']
        expected = [f'dangling-link: {path}' for path in paths]

        for cached in (False, True):
            done = self.call(root=alias)
            self.assertEqual(0, done.returncode, done.stdout + done.stderr)
            receipt = json.loads(done.stdout)
            self.assertEqual(('ok', 1, 1, cached), tuple(receipt[key] for key in
                             ('status', 'namespaces_loadable', 'namespaces_total', 'cached')))
            self.assertEqual(paths, receipt['dangling_links'])
            self.assertEqual(expected, receipt['detail'].splitlines())
            self.assertIn('warning: dangling symlinks skipped', done.stderr)
            self.assertEqual(expected, [line.strip() for line in done.stderr.splitlines()
                                        if line.strip().startswith('dangling-link:')])

        cache = Path(receipt['cache_path'])
        before = json.loads(cache.read_text())
        file.unlink()
        done = self.call(root=alias)
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        receipt = json.loads(done.stdout)
        self.assertTrue(receipt['cached'])
        self.assertEqual(paths[:1], receipt['dangling_links'])
        self.assertEqual(expected[0], receipt['detail'])

        target = self.base / 'datastar-helpers/src/datastar_kit/core.clj'
        target.parent.mkdir(parents=True)
        target.write_text('(ns datastar-kit.core)')
        done = self.call(root=alias)
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        receipt = json.loads(done.stdout)
        self.assertEqual(2, receipt['namespaces_total'])
        self.assertFalse(receipt['cached'])
        self.assertNotIn('detail', receipt)
        self.assertNotIn('dangling_links', receipt)
        self.assertNotIn('warning:', done.stderr)
        after = json.loads(cache.read_text())
        self.assertNotEqual(before['census_key'], after['census_key'])
        self.assertEqual(before['env_key'], after['env_key'])

    def test_census_classpath_collects_dangling_entries(self):
        src = self.write('src/core.clj', '(ns core)').parent
        link = self.root / 'test'
        link.symlink_to('absent', target_is_directory=True)
        self.pathfile.write_text('test:src:not-created\n')
        classpath = bb.census_classpath(self.root, ':test', SimpleNamespace(classpath_file=self.pathfile))
        self.assertEqual([src], classpath.directories)
        self.assertEqual([], classpath.errors)
        self.assertEqual({link}, classpath.dangling_links)

    @unittest.skipUnless(shutil.which('bb'), 'bb is required')
    def test_dangling_classpath_entry(self):
        self.write('src/core.clj', '(ns core)')
        (self.root / 'test').symlink_to('absent', target_is_directory=True)
        (self.root / 'src/nested').symlink_to('absent', target_is_directory=True)
        done = self.call()
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        receipt = json.loads(done.stdout)
        self.assertEqual(('ok', 1), (receipt['status'], receipt['namespaces_loadable']))
        self.assertEqual(['src/nested', 'test'], receipt['dangling_links'])
        self.assertEqual('dangling-link: src/nested\ndangling-link: test', receipt['detail'])
        self.assertIn('warning: dangling symlinks skipped', done.stderr)
        self.assertIn('dangling-link: test', done.stderr)

    @unittest.skipUnless(shutil.which('bb'), 'bb is required')
    def test_source_stat_failure(self):
        src = self.root / 'src'
        src.mkdir()
        broken = src / 'broken.clj'
        broken.symlink_to(broken.name)
        self.assert_source_unreadable(broken)
        self.assertFalse((self.root / '.dev-loop/bb/census.json').exists())

    def test_resolve_bb(self):
        installed = self.base / '.local/share/kaocha-sublime/bb/1.13.224/bb'
        installed.parent.mkdir(parents=True)
        installed.touch(mode=0o755)
        with patch.object(bb.Path, 'home', return_value=self.base), \
             patch.object(bb.shutil, 'which', return_value='/path/bb'):
            self.assertEqual('/path/bb', bb.resolve_bb(None))
            self.assertEqual(str(installed), bb.resolve_bb('1.13.224'))
            self.assertEqual('/path/bb', bb.resolve_bb('1.13.219'))
        self.assertEqual('1.13.224', bb.parse_version('babashka v1.13.224\n'))

    def test_receipt_and_summary(self):
        rows = [
            dict(loads=True, tests=2, cause=None),
            dict(loads=False, tests=3, cause='other'),
            dict(loads=False, tests=0, cause='other'),
            dict(loads=False, tests=0, cause='java-class'),
            dict(loads=False, tests=0, cause='missing-namespace'),
            dict(loads=False, tests=0, cause='unresolved-symbol'),
        ]
        receipt, summary = bb.report(self.root, self.pathfile, dict(
            bb_version='1.13.224', bb_pinned=True, namespaces=rows), False)
        self.assertEqual('dev-loop.v1', receipt['schema'])
        self.assertEqual('ok', receipt['status'])
        self.assertEqual(str(self.pathfile), receipt['cache_path'])
        self.assertEqual((1, 6, 2, 5), tuple(receipt[key] for key in
                         ('namespaces_loadable', 'namespaces_total', 'tests_loadable', 'tests_total')))
        self.assertEqual({'other': 2, 'java-class': 1, 'missing-namespace': 1}, receipt['top_causes'])
        self.assertEqual('bb census (bb 1.13.224, pinned): 1/6 namespaces load (16.7%), 2/5 tests (40.0%)',
                         summary.splitlines()[0])

    @unittest.skipUnless(shutil.which('bb'), 'bb is required')
    def test_native_census(self):
        self.write('bb.edn', 'invalid configuration')
        self.write('.bb-version', '0.0.0\n')
        self.write('test/fixtures/good_test.clj', '''(ns ^:private fixtures.good-test
          (:require [clojure.test :refer [deftest]]))
          (deftest a (throw (Exception. "tests must never run")))
          (deftest b)
          (comment (deftest not-interned))
        ''')
        self.write('src/fixtures/java.clj', '(ns fixtures.java (:import java.awt.image.BufferedImage))')
        self.write('src/fixtures/jdbc.clj', '(ns fixtures.jdbc (:require [next.jdbc]))')
        self.write('src/fixtures/interface.clj', '(ns fixtures.interface) (definterface Thing)')
        self.write('src/fixtures/jar.clj', '(ns fixtures.jar (:require [fixture.in-jar]))')
        self.write('src/fixtures/prints.clj', '(ns fixtures.prints) (print "noise")')
        jar = self.root / 'fixture.jar'
        with zipfile.ZipFile(jar, 'w') as archive:
            archive.writestr('fixture/in_jar.clj', '(ns fixture.in-jar) (definterface Thing)')
        self.pathfile.write_text(f'test:src:{jar}\n')
        done = self.call()
        self.assertEqual(0, done.returncode, done.stderr + done.stdout)
        receipt = json.loads(done.stdout)
        self.assertFalse(receipt['cached'])
        self.assertFalse(receipt['bb_pinned'])
        self.assertNotIn('noise', done.stdout)
        cache = Path(receipt['cache_path'])
        self.assertEqual(self.pathfile.read_text().rstrip('\n'), (cache.parent / 'classpath').read_text())
        self.assertEqual('{}', (cache.parent / 'empty-bb.edn').read_text().strip())
        by_ns = {row['ns']: row for row in json.loads(cache.read_text())['namespaces']}
        self.assertEqual(6, len(by_ns))
        self.assertEqual(2, by_ns['fixtures.good-test']['tests'])
        self.assertFalse(by_ns['fixtures.good-test']['tests_estimated'])
        self.assertEqual('test', by_ns['fixtures.good-test']['kind'])
        self.assertEqual('source', by_ns['fixtures.prints']['kind'])
        self.assertTrue(by_ns['fixtures.prints']['loads'])
        for suffix, cause in [('java', 'java-class'), ('jdbc', 'missing-namespace'),
                              ('interface', 'class-defining-form'), ('jar', 'jvm-only-library')]:
            row = by_ns['fixtures.' + suffix]
            self.assertFalse(row['loads'])
            self.assertTrue(row['tests_estimated'])
            self.assertEqual(cause, row['cause'], row)
        self.assertIn('fixture.jar', by_ns['fixtures.jar']['detail'])
        self.assertTrue(json.loads(self.call().stdout)['cached'])
        key = json.loads(cache.read_text())['env_key']
        with zipfile.ZipFile(jar, 'w') as archive:
            archive.writestr('fixture/in_jar.clj', '(ns fixture.in-jar)')
        self.assertFalse(json.loads(self.call().stdout)['cached'])
        new_data = json.loads(cache.read_text())
        self.assertEqual(key, new_data['env_key'])
        self.assertTrue(next(row for row in new_data['namespaces'] if row['ns'] == 'fixtures.jar')['loads'])

    def test_cache_hit(self):
        # This stand-in makes the number of probe processes observable.
        self.write('src/core.clj', '(ns core)')
        self.write('src/other.clj', '(ns other)')
        fake = self.write('bin/bb', '''#!/bin/sh
if [ "$1" = --version ]; then
  echo "babashka v1.13.224"
else
  expr=
  for arg in "$@"; do expr=$arg; done
  case "$expr" in
    *PushbackReader*)
      echo read >> probe-log
      cat >reader-input
      printf '%s\\n' '{"src/core.clj":"core","src/other.clj":"other"}'
      exit
      ;;
  esac
  echo probed >> probe-log
  printf '%s 0\\n' "$(printf '%s' "$expr" | sed -n 's/.*"\\(census-[a-f0-9]*\\)".*/\\1/p')"
fi
''')
        fake.chmod(0o755)
        env = dict(os.environ, PATH=f'{fake.parent}:{os.environ["PATH"]}')
        for flags, cached in [((), False), ((), True), (('--refresh',), False), ((), True)]:
            done = self.call(*flags, env=env)
            self.assertEqual(0, done.returncode, done.stdout + done.stderr)
            receipt = json.loads(done.stdout)
            self.assertTrue(receipt['namespaces_loadable'])
            self.assertEqual(cached, receipt['cached'])
        self.assertEqual(['read', 'probed', 'probed'] * 2, (self.root / 'probe-log').read_text().splitlines())
        self.assertEqual(['src/core.clj', 'src/other.clj'], json.loads((self.root / 'reader-input').read_text()))

    def test_typed_refusals(self):
        with patch.object(bb.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(bb.CensusError, 'bb'):
                bb.bb_version(bb.resolve_bb(None))
        with patch.object(bb.subprocess, 'run', return_value=subprocess.CompletedProcess(
                [], 1, '', 'the tools.deps error')):
            with self.assertRaisesRegex(bb.CensusError, 'the tools.deps error'):
                bb.read_classpath(self.root, ':test', None)
        (self.root / 'deps.edn').unlink()
        done = self.call()
        self.assertEqual(2, done.returncode)
        receipt = json.loads(done.stdout)
        self.assertEqual('no-deps-edn', receipt['cause'])

    @unittest.skipUnless(os.environ.get('KAOCHA_SUBLIME_NATIVE_CLOJURE') == '1'
                         and shutil.which('clojure') and shutil.which('bb'), 'Anvil native integration')
    def test_native_spath(self):
        self.write('test/core_test.clj', '(ns core-test (:require [clojure.test :refer [deftest]])) (deftest a)')
        done = self.call(classpath=False)
        self.assertEqual(0, done.returncode, done.stderr + done.stdout)
        receipt = json.loads(done.stdout)
        self.assertEqual((1, 1), (receipt['namespaces_loadable'], receipt['tests_loadable']))
