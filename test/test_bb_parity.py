import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

# INTENT-TEST: LOOP-BB-PARITY-046
BIN = Path(__file__).resolve().parents[1] / 'bin'
sys.path.insert(0, str(BIN))
import sublime_bb

loader = importlib.machinery.SourceFileLoader('parity_loop', str(BIN / 'sublime-loop'))
spec = importlib.util.spec_from_loader(loader.name, loader)
loop = importlib.util.module_from_spec(spec)
loader.exec_module(loop)


def evidence(ns, assertions):
    return {
        'status': 'pass', 'counts': {'tests': 1, 'pass': assertions, 'fail': 0, 'error': 0},
        'test-evidence-complete': True,
        'test-evidence': [{'test': f'{ns}/works', 'verdict': 'pass', 'assertions': assertions}],
    }


class BbParityTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        directory = Path(scratch.name)
        self.root = directory / 'project'
        self.root.mkdir()
        self.alias = directory / 'link'
        self.alias.symlink_to(self.root, target_is_directory=True)
        (self.root / 'deps.edn').write_text('{}')
        (self.root / '.bb-version').write_text('1.13.224\n')
        self.state = directory / 'state'
        self.cache = self.root / '.dev-loop/bb'
        self.cache.mkdir(parents=True)
        self.start_patch(patch('pathlib.Path.home', return_value=self.state))
        self.start_patch(patch.object(sublime_bb, 'resolve_bb', return_value='/mock/bb'))
        self.start_patch(patch.object(sublime_bb, 'check_version', return_value='1.13.224'))
        self.start_patch(patch.object(sublime_bb, 'read_classpath', return_value=str(self.alias)))
        self.start_patch(patch.object(sublime_bb, 'discover', return_value=[
            {'ns': 'alpha-test'}, {'ns': 'beta-test'}, {'ns': 'library'},
        ]))
        self.start_patch(patch.object(sublime_bb, 'probe', side_effect=lambda command, root, origin, row, **options:
                                    dict(row, loads=True, tests=int(row['ns'] != 'library'), cause=None)))
        self.bb = self.start_patch(patch.object(sublime_bb, 'run_check', side_effect=self.run_bb))
        self.jvm = self.start_patch(patch.object(subprocess, 'run', side_effect=self.run_jvm))
        self.jvm_results = {}
        self.ready = True

    def start_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def run_bb(self, command, root, names, *args, **kwargs):
        self.assertEqual(root, self.root.resolve())
        self.assertEqual(len(names), 1)
        return evidence(names[0], 2)

    def run_jvm(self, command, **kwargs):
        if command[0] == 'git':
            return _subprocess_run(command, **kwargs)
        self.assertEqual(Path(command[2]), self.root.resolve())
        ns = command[-1]
        if ns == 'status':
            receipt = {'status': 'ready' if self.ready else 'stopped'}
        elif ns == 'up':
            receipt = {'status': 'ready'}
        else:
            self.assertIn('--test-evidence', command)
            receipt = self.jvm_results.get(ns, evidence(ns, 2))
            receipt = dict(receipt, root=str(self.root.resolve()), checks=[ns])
        return subprocess.CompletedProcess(command, 0, json.dumps(receipt), '')

    def invoke(self, command, *args, code=0, root=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            actual = loop.main([command, '--root', str(root or self.alias), *args])
        self.assertEqual(actual, code, stdout.getvalue() + stderr.getvalue())
        return stdout.getvalue(), stderr.getvalue()

    def parity(self, *args, code=0):
        stdout, _ = self.invoke('parity', '--json', *args, code=code)
        return json.loads(stdout)

    def records(self):
        return list(self.state.glob('.local/state/kaocha-sublime/bb/verified/*/*.json'))

    def test_agreement_writes_verification(self):
        result = self.parity()
        self.assertEqual((result['status'], result['compared'], result['agreed']), ('pass', 2, 2))
        self.assertEqual([call.args[2] for call in self.bb.call_args_list], [['alpha-test'], ['beta-test']])
        self.assertEqual([call.args[0][-1] for call in self.jvm.call_args_list],
                         ['status', 'alpha-test', 'beta-test'])
        [record] = self.records()
        self.assertEqual(record.stem, result['env_key'])
        self.assertEqual(json.loads(record.read_text())['namespaces'], ['alpha-test', 'beta-test'])

    def test_assertion_difference_drops_namespace(self):
        self.jvm_results['beta-test'] = evidence('beta-test', 3)
        result = self.parity(code=1)
        self.assertEqual(result['differed'], [
            dict(ns='beta-test', test='beta-test/works', field='assertions', bb=2, jvm=3),
        ])
        self.assertEqual(result['dropped'], ['beta-test'])
        self.assertEqual(result['unverified'], [])
        self.assertFalse(self.records())
        event = json.loads((self.cache / 'dropped.jsonl').read_text())
        self.assertEqual((event['ns'], event['reason'], event['env_key']),
                         ('beta-test', 'parity-differ', result['env_key']))
        self.assertEqual(self.parity()['agreed'], 1)

    def test_incomplete_jvm_is_unverified(self):
        self.jvm_results['beta-test'] = dict(evidence('beta-test', 2), **{'test-evidence-complete': False})
        result = self.parity(code=2)
        self.assertEqual((result['status'], result['compared'], result['unverified']),
                         ('unknown', 1, ['beta-test']))
        self.assertFalse(self.records())
        self.assertFalse((self.cache / 'dropped.jsonl').exists())

    def test_different_membership_and_verdict_name_each_var(self):
        self.jvm_results['beta-test'] = {
            'status': 'fail', 'counts': {'tests': 2, 'pass': 1, 'fail': 1, 'error': 0},
            'test-evidence-complete': True,
            'test-evidence': [
                dict(test='beta-test/works', verdict='fail', assertions=1),
                dict(test='beta-test/extra', verdict='pass', assertions=1),
            ],
        }
        result = self.parity(code=1)
        self.assertEqual([(d['test'], d['field']) for d in result['differed']], [
            ('beta-test/extra', 'membership'), ('beta-test/works', 'verdict'), ('beta-test/works', 'assertions'),
        ])

    def test_jvm_check_requests_per_test_evidence(self):
        runner = SimpleNamespace(
            root=self.root, aliases=':test', taint=self.root / 'tainted',
            require_aliases=Mock(), run_once=Mock(return_value=({}, 'source', 'source', True)),
            run_budget={'per_core_start': 0},
        )
        session = {'environment': loop.environment_fingerprint(self.root, ':test'), 'generation': 'test'}
        options = loop.check_options(loop.parse(['check', '--test-evidence', 'alpha-test']))
        loop.Loop.check(runner, session, ['alpha-test'], **options)
        self.assertIs(runner.run_once.call_args.args[-1], True)

    def test_opt_in_requires_current_verification(self):
        marker = self.root / '.bb-first'
        _, stderr = self.invoke('bb-opt-in', 'auto', code=2)
        self.assertIn('sublime-loop parity', stderr)
        self.assertFalse(marker.exists())
        self.parity()
        self.invoke('bb-opt-in', 'auto')
        self.assertEqual(marker.read_text(), 'auto\n')
        (self.root / 'deps.edn').write_text('{:paths ["test"]}')
        _, stderr = self.invoke('bb-opt-in', 'shadow', code=2)
        self.assertIn('sublime-loop parity', stderr)
        self.assertEqual(marker.read_text(), 'auto\n')

    def test_verification_is_bound_to_the_canonical_project(self):
        second = self.root.parent.resolve() / 'other-project'
        second.mkdir()
        for root, ns in ((self.root, 'alpha-test'), (second, 'unrelated-test')):
            (root / 'alpha_test.clj').write_text(f'(ns {ns}) (clojure.test/deftest t (clojure.test/is true))')
        for name in ('deps.edn', '.bb-version'):
            shutil.copyfile(self.root / name, second / name)
        with patch.object(sublime_bb, 'read_classpath', side_effect=lambda root, *_: str(root)):
            verified = self.parity()
            [record] = self.records()
            self.assertEqual(record.stem, verified['env_key'])
            self.assertEqual(record.parent.name, hashlib.sha256(bytes(self.root.resolve())).hexdigest()[:16])
            self.assertEqual(json.loads(record.read_text())['root'], str(self.root.resolve()))
            self.assertEqual(verified['env_key'], sublime_bb.environment_key(
                second, (second / 'deps.edn').read_bytes(), ':test', '1.13.224', str(second)))
            _, stderr = self.invoke('bb-opt-in', code=2, root=second)
            self.assertIn('sublime-loop parity', stderr)
            self.assertFalse((second / '.bb-first').exists())
            second_record = sublime_bb.verified_path(second, verified['env_key'])
            second_record.parent.mkdir(parents=True)
            shutil.copyfile(record, second_record)
            _, stderr = self.invoke('bb-opt-in', code=2, root=second)
            self.assertIn('sublime-loop parity', stderr)
            self.assertFalse((second / '.bb-first').exists())
            self.invoke('bb-opt-in', root=self.alias)
            self.assertEqual((self.root / '.bb-first').read_text(), 'shadow\n')

    # INTENT-TEST: LOOP-CLI-INTERMIXED-056
    def test_parity_and_opt_in_use_explicit_aliases(self):
        aliases = ':test:run-tests:sublime'
        with patch.object(sublime_bb, 'read_classpath', return_value=str(self.alias)) as classpath:
            result = self.parity('--aliases', aliases)
            self.assertEqual(result['agreed'], 2)
            self.assertTrue(all(call.args[1] == aliases for call in classpath.call_args_list))
            self.assertTrue(all(call.args[0][3:5] == ['--aliases', aliases]
                                for call in self.jvm.call_args_list))
            self.invoke('bb-opt-in', 'shadow', code=2)
            self.invoke('bb-opt-in', 'shadow', '--aliases', aliases)
            classpath.assert_called_with(self.root.resolve(), aliases, None)
        self.assertEqual((self.root / '.bb-first').read_text(), 'shadow\n')

    def test_limit_and_jvm_consent(self):
        self.ready = False
        result = self.parity(code=2)
        self.assertEqual(result['compared'], 0)
        self.bb.assert_not_called()
        self.assertEqual([call.args[0][-1] for call in self.jvm.call_args_list], ['status'])
        result = self.parity('--yes-start-jvm', '--limit', '1', code=2)
        self.assertEqual((result['agreed'], result['unverified']), (1, ['beta-test']))
        self.assertFalse(self.records())

    @unittest.skipUnless(shutil.which('bb'), 'requires bb')
    def test_native_bb_per_test_evidence(self):
        (self.root / 'alpha_test.clj').write_text('''
(ns alpha-test (:require [clojure.test :refer [deftest is]]))
(deftest one (is true))
(deftest two (is true) (is false))
''')
        bb = shutil.which('bb')
        classpath = os.pathsep.join(map(str, (BIN.parent / 'bb', self.alias)))
        command = [bb, '--classpath', classpath, '-m', 'kaocha-sublime-bb.runner']
        with tempfile.TemporaryFile() as output:
            receipt = _bb_run(command, self.alias, ['alpha-test'], 15, output)
        self.assertTrue(receipt['test-evidence-complete'])
        self.assertCountEqual(receipt['test-evidence'], [
            dict(test='alpha-test/one', verdict='pass', assertions=1),
            dict(test='alpha-test/two', verdict='fail', assertions=2),
        ])


_subprocess_run = subprocess.run
_bb_run = sublime_bb.run_check
