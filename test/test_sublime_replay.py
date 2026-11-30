"""Offline replay over a historical focus list with mocked runtime checks."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from test_sublime_loop import SCRIPT, cli


# INTENT-TEST: LOOP-BB-REPLAY-045
class ReplayTest(unittest.TestCase):
    def setUp(self):
        import sublime_replay

        self.replay = sublime_replay
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, KAOCHA_SUBLIME_STATE_DIR=str(self.home / 'stats')))
        self.root = self.home / 'project'
        self.root.mkdir()
        (self.root / 'deps.edn').write_text('{}')
        self.history = self.home / 'focus.tsv'
        self.history.write_text(
            'timestamp\tcwd\tnamespaces\n'
            '2026-11-29T08:00:00Z\t/old/project/\tx.ok-test/foo\n'
            '\t/old/repo\tx.diff-test\n'
            '\t/old/project\tx.jvm-test\n'
            '\t/old/repo\tx.gone-test\n'
            '\t/old/elsewhere\tx.ok-test\n'
            '\t\tx.ok-test\n'
        )
        self.log = self.home / 'stats' / 'stats.jsonl'
        self.catalog = self.enterContext(patch.object(self.replay, 'prepare_catalog',
                                                      return_value={'x.ok-test', 'x.diff-test', 'x.jvm-test'}))
        self.route = self.enterContext(patch.object(self.replay.sublime_bb, 'check_command',
                                                    side_effect=self.route_bb))
        self.bb = self.enterContext(patch.object(self.replay.sublime_bb, 'run_check', side_effect=self.run_bb))
        self.jvm = self.enterContext(patch.object(self.replay, 'jvm_command', side_effect=self.run_jvm))
        self.ready = True

    def route_bb(self, root, cache, aliases, names):
        self.assertEqual(root, self.root)
        if names == ['x.jvm-test']:
            raise self.replay.sublime_bb.CensusError('not-a-candidate', 'x.jvm-test: java-class')
        return ['fake-bb'], '1.13.224', 'bb-key'

    @staticmethod
    def receipt(status='pass', assertions=2, **extra):
        counts = {'tests': 1, 'pass': assertions, 'fail': 0, 'error': 0, 'assertions': assertions}
        return dict(status=status, counts=counts, **extra)

    def run_bb(self, command, root, names, budget, output):
        self.assertEqual(root, self.root)
        if names == ['x.diff-test']:
            return self.receipt(assertions=3)
        return self.receipt(tests=['x.ok-test/foo'])

    def run_jvm(self, script, root, aliases, focus, command, *args):
        self.assertEqual(root, self.root)
        if command == 'status':
            return {'status': 'ready' if self.ready else 'stopped'}
        if command == 'up':
            self.ready = True
            focus.write_text(json.dumps({'started': True}) + '\n')
            return {'status': 'ready'}
        focus.write_text(json.dumps({'running': True, 'env_key': 'jvm-key'}) + '\n')
        if 'x.gone-test' in args:
            return dict(root=str(root), status='unknown', stage='load', wall_s=1)
        return self.receipt(root=str(root), wall_s=1, **{'test-timings': [{'test': 'x.ok-test/foo'}]})

    def run_replay(self, *args, root=None):
        output, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(stderr):
            result = self.replay.replay_command(
                ['--root', str(root if root is not None else self.root), '--from', str(self.history), *args],
                SCRIPT, cli.resolve_root, lambda _: self.home / 'repo',
                cli.default_aliases, cli.valid_target)
        return result, output.getvalue(), stderr.getvalue()

    def test_replay_fixture(self):
        self.replay.sublime_stats.append_check(
            self.replay.sublime_stats.jvm_row(dict(root=str(self.root), status='pass', wall_s=42),
                                              ['x.prior-test'], False, True, None) |
            dict(replay=True, replay_id='previous'))
        code, output, _ = self.run_replay()
        self.assertEqual(code, 0)
        self.assertIn('Lines kept: 4, skipped (other repo): 1, unattributed: 1, stale: 1', output)
        self.assertIn('BB eligible: 2, agree: 1, disagree: 1', output)
        self.assertIn('jvm: 2 checks, median 1.000 s', output)
        self.assertIn('shadow: 2 checks', output)
        self.assertIn('Could be served by bb: 50.0%', output)
        self.assertIn('Disagreements: 1 (x.diff-test)', output)
        rows = [json.loads(line) for line in self.log.read_text().splitlines()][1:]
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(row['replay'] is True for row in rows))
        self.assertEqual(len({row['replay_id'] for row in rows}), 1)
        self.assertEqual([row.get('agree') for row in rows], [True, False, None, None])
        self.assertEqual([row['route_reason'] for row in rows[2:]],
                         ['x.jvm-test: java-class', 'stale-namespace: x.gone-test'])
        self.assertTrue(all(row['jvm_running'] for row in rows))
        self.assertEqual(rows[2]['env_key'], 'jvm-key')
        self.assertEqual(self.bb.call_count, 2)
        self.assertEqual([call.args[4] for call in self.jvm.call_args_list], ['status'] + ['check'] * 4)
        self.assertEqual(set(self.root.iterdir()), {self.root / 'deps.edn'})

    def test_dry_run_and_limit(self):
        code, output, _ = self.run_replay('--dry-run', '--all-lines')
        self.assertEqual(code, 0)
        self.assertIn('Lines kept: 6, skipped (other repo): 0, unattributed: 1, stale: 1', output)
        self.assertIn('BB eligible: 4, agree: 0, disagree: 0', output)
        _, output, _ = self.run_replay('--dry-run', '--limit', '1')
        self.assertIn('Lines kept: 1, skipped (other repo): 1, unattributed: 1, stale: 0, limited: 3', output)
        self.jvm.assert_not_called()
        self.bb.assert_not_called()
        self.assertFalse(self.log.exists())

    def test_replay_accepts_unresolved_root_and_history_alias(self):
        alias = self.home / 'project-alias'
        alias.symlink_to(self.root, target_is_directory=True)
        self.history.write_text(f'timestamp\tcwd\tnamespaces\n\t{alias}\tx.ok-test/foo\n')

        code, output, _ = self.run_replay(root=alias)
        self.assertEqual(code, 0)
        self.assertIn('Lines kept: 1, skipped (other repo): 0, unattributed: 0', output)
        self.assertIn('BB eligible: 1, agree: 1, disagree: 0', output)
        self.assertEqual(json.loads(self.log.read_text())['root'], str(self.root))

    def test_warm_jvm_consent(self):
        self.ready = False
        code, _, stderr = self.run_replay()
        self.assertEqual(code, 2)
        self.assertIn('--yes-start-jvm', stderr)
        self.catalog.assert_not_called()
        self.bb.assert_not_called()
        self.assertFalse(self.log.exists())
        code, _, _ = self.run_replay('--yes-start-jvm', '--limit', '1')
        self.assertEqual(code, 0)
        row = json.loads(self.log.read_text())
        self.assertIs(row['jvm_running'], False)
        self.assertIs(row['jvm_started'], True)

    def test_invalid_history_fails_before_work(self):
        self.history.write_text('timestamp\tcwd\tnamespaces\n\t\t--perf\n')
        code, _, stderr = self.run_replay('--all-lines')
        self.assertEqual(code, 2)
        self.assertIn('line 2', stderr)
        self.catalog.assert_not_called()
        self.jvm.assert_not_called()

    def test_missing_census_routes_jvm_and_leaves_stale_unknown(self):
        self.catalog.side_effect = self.replay.sublime_bb.CensusError('no-bb', 'No bb executable found')
        code, output, _ = self.run_replay('--limit', '1')
        self.assertEqual(code, 0)
        self.assertIn('stale: unknown', output)
        self.assertIn('BB eligible: 0', output)
        self.assertEqual(json.loads(self.log.read_text())['route_reason'], 'no-bb: No bb executable found')
        self.bb.assert_not_called()

    def test_replay_honors_existing_pin(self):
        (self.root / '.bb-version').write_text('1.13.219\n')
        code, output, _ = self.run_replay('--limit', '1')
        self.assertEqual(code, 0)
        self.assertIn('BB eligible: 0', output)
        self.assertIn('.bb-version requires 1.13.219; found 1.13.224', output)
        self.bb.assert_not_called()

    def test_comparison_membership(self):
        jvm = self.receipt(tests=['x.ok-test/foo'])
        bb = self.receipt(tests=['x.ok-test/bar'])
        self.assertFalse(self.replay.comparison(jvm, bb)['agree'])
        self.assertTrue(self.replay.comparison(jvm, self.receipt())['agree'])
        different_count = self.receipt()
        different_count['counts']['tests'] = 2
        self.assertFalse(self.replay.comparison(jvm, different_count)['agree'])

    def test_incomplete_comparisons_are_not_eligible(self):
        for jvm, bb in (
                ({'status': 'fail', 'stage': 'reload'}, {'status': 'unknown', 'cause': 'timeout'}),
                (self.receipt(), {'status': 'unknown', 'counts': self.receipt()['counts']}),
                (self.receipt(), {'status': 'pass', 'counts': {'tests': 1}}),
                (self.receipt(), {'status': 'pass', 'counts': {'tests': 0, 'assertions': 2}}),
        ):
            with self.subTest(jvm=jvm, bb=bb):
                pair = self.replay.comparison(jvm, bb)
                self.assertIsNone(pair['agree'])
                self.assertEqual(pair['skip_reason'], 'incomplete-evidence')

        self.bb.side_effect = self.replay.sublime_bb.CensusError('timeout', 'babashka timed out')
        code, output, _ = self.run_replay('--limit', '1')
        self.assertEqual(code, 0)
        self.assertIn('BB eligible: 0, agree: 0, disagree: 0, incomplete: 1', output)
        self.assertIn('Could be served by bb: 0.0%', output)
        row = json.loads(self.log.read_text())
        self.assertIs(row['replay_eligible'], False)
        self.assertIsNone(row['agree'])


@unittest.skipUnless(os.environ.get('KAOCHA_SUBLIME_NATIVE_CLOJURE') == '1'
                     and all(shutil.which(tool) for tool in ('bb', 'clojure', 'clj-nrepl-eval')),
                     'requires opt-in native Babashka and warm JVM tools')
class NativeReplayTest(unittest.TestCase):
    def test_native_replay_preserves_project_and_latest_receipt(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        root = directory / 'sample'
        (root / 'test').mkdir(parents=True)
        project = {
            'deps.edn': '{:aliases {:test {:extra-paths ["test"]}}}\n',
            'tests.edn': '#kaocha/v1 {:tests [{:id :unit :test-paths ["test"]}]}\n',
            'test/sample_test.clj': (
                '(ns sample-test (:require [clojure.test :refer [deftest is]]))\n'
                '(deftest works (is (= 1 1)))\n'),
        }
        for file, content in project.items():
            (root / file).write_text(content)
        source = directory / 'history.tsv'
        source.write_text(f'timestamp\tcwd\tnamespaces\n\t{root}\tsample-test/works\n')
        state = directory / 'stats'
        env = dict(os.environ, KAOCHA_SUBLIME_STATE_DIR=str(state))

        def run(*args):
            return subprocess.run([SCRIPT, '--root', str(root), *args], cwd=root, env=env,
                                  capture_output=True, text=True, timeout=90)

        self.addCleanup(run, 'down')
        ready = run('up')
        self.assertEqual(ready.returncode, 0, ready.stdout + ready.stderr)
        latest = root / '.dev-loop/last-result.json'
        before = latest.read_bytes()
        replay = run('replay', '--from', str(source))
        self.assertEqual(replay.returncode, 0, replay.stdout + replay.stderr)
        self.assertIn('BB eligible: 1, agree: 1, disagree: 0, incomplete: 0', replay.stdout)
        self.assertEqual(latest.read_bytes(), before)
        self.assertEqual({str(path.relative_to(root)): path.read_text()
                          for path in root.rglob('*') if path.is_file()
                          and path.relative_to(root).parts[0] not in ('.dev-loop', '.cpcache')}, project)
        rows = [json.loads(line) for line in (state / 'stats.jsonl').read_text().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertIs(rows[0]['replay'], True)
        self.assertIs(rows[0]['agree'], True)
        self.assertEqual([rows[0][side]['assertions'] for side in ('jvm', 'bb')], [1, 1])
