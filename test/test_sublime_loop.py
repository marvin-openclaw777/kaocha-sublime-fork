"""Tests for bin/sublime-loop. No JVM: liveness is decided by injectable probes.

Run: python3 -m unittest discover -s test -p 'test_*.py' -v
"""
import importlib.machinery
import importlib.util
import io
import json
import os
import select
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout

from stats_test_support import isolate_stats as setUpModule

SCRIPT = Path(__file__).resolve().parent.parent / 'bin' / 'sublime-loop'
sys.path.insert(0, str(SCRIPT.parent))


def load_cli():
    loader = importlib.machinery.SourceFileLoader('sublime_loop', str(SCRIPT))
    spec = importlib.util.spec_from_loader('sublime_loop', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


cli = load_cli()

class IntermixedArgumentsTest(unittest.TestCase):
    def cases(self):
        target = 'sample.core-test'
        other = 'other.core-test/works'
        flags = ['--root', '/project', '--aliases', ':test:run-tests:sublime']
        return [
            (flags + ['check', '--test-evidence', target], 'check', [target]),
            (flags + ['check', target], 'check', [target]),
            (flags + ['--runtime', 'auto', 'bb-check', target], 'bb-check', [target]),
            (flags + ['bb-check', '--runtime=bb', target], 'bb-check', [target]),
            (['--jvm-receipt', '/receipt.json', *flags, 'bb-shadow', target,
              '--root', '/project'], 'bb-shadow', [target]),
            (flags + ['bb-shadow', '--jvm-receipt', '/receipt.json', target],
             'bb-shadow', [target]),
            (flags + ['check', '--timeout', '30', target, '--repeat=2', other, '--slowest', '5'],
             'check', [target, other]),
            (flags + ['check', '--perf', '--', target, '--repeat'], 'check', [target, '--repeat']),
            (flags + ['--', 'check', target, '--perf'], 'check', [target, '--perf']),
        ]

    # INTENT-TEST: LOOP-CLI-INTERMIXED-056
    def test_intermixed_targets(self):
        for argv, command, names in self.cases():
            with self.subTest(argv=argv):
                args = cli.parse(argv)
                self.assertEqual((args.command, args.names), (command, names))

    # INTENT-TEST: LOOP-CLI-INTERMIXED-056
    @unittest.skipUnless(shutil.which('python3.10'), 'python3.10 is not on PATH')
    def test_intermixed_targets_on_python310(self):
        parse = """
import json
import runpy
import sys
sys.path.insert(0, sys.argv[1])
args = runpy.run_path(sys.argv[2])['parse'](sys.argv[3:])
print(json.dumps([args.command, args.names]))
"""
        for argv, command, names in self.cases():
            with self.subTest(argv=argv):
                result = subprocess.run(
                    ['python3.10', '-c', parse, str(SCRIPT.parent), str(SCRIPT), *argv],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), [command, names])


GEN = '11111111-2222-3333-4444-555555555555'


def record(root, pid, port=45678, generation=GEN):
    return {'root': str(root), 'pid': pid, 'generation': generation,
            'role': 'test-only', 'port': port}


def marker_command(root, generation=GEN):
    return ('/usr/bin/java -Xmx512m -Ddev.loop.generation=' + generation +
            ' -Ddev.loop.root=' + str(root) + ' -classpath x clojure.main -m kaocha-sublime.runner')


def fake_probe(exists=True, zombie=False, command=''):
    return lambda pid: {'exists': exists, 'zombie': zombie, 'command': command}


def dead_pid():
    process = subprocess.Popen(['true'])
    process.wait()
    return process.pid


class Workspace(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        (self.root / 'deps.edn').write_text('{}')
        self.run_dir = self.root / '.dev-loop'
        self.run_dir.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def write_session(self, session):
        (self.run_dir / 'session.json').write_text(json.dumps(session))

    def invoke(self, *args):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cli.main(['--root', str(self.root), *args])
        return json.loads(out.getvalue().strip().splitlines()[-1]), code

    def archives(self):
        return sorted(self.run_dir.glob('session.stale-*.json'))

    def shell_cwd(self):
        """The path a script launched with cwd=self.root sees as $PWD. Computed by a shell,
        never assumed: on macOS a temp dir under /var is reached through a symlink, so
        comparing a script's own path text with str(self.root) is not comparing like with
        like. Anything that asserts on a path a script printed goes through this."""
        return subprocess.run(['bash', '-c', 'printf %s "$PWD"'], cwd=self.root,
                              capture_output=True, text=True, check=True).stdout


@unittest.skipUnless(os.environ.get('KAOCHA_SUBLIME_NATIVE_CLOJURE') == '1'
                     and all(shutil.which(tool) for tool in ('clojure', 'clj-nrepl-eval')),
                     'requires opt-in native Clojure CLI and clj-nrepl-eval')
class NativeRecycleTest(unittest.TestCase):
    # INTENT-TEST: LOOP-RECYCLE-METASPACE-048
    def test_native_metaspace_recycle_lifecycle(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='ks-metaspace-'))).resolve()
        root = directory / 'project'
        (root / 'test').mkdir(parents=True)
        (root / 'deps.edn').write_text('{:aliases {:test {:extra-paths ["test"]}}}')
        (root / 'tests.edn').write_text('#kaocha/v1 {:tests [{:id :unit :test-paths ["test"]}]}')
        (root / 'test/sample_test.clj').write_text(
            '(ns sample-test (:require [clojure.test :refer [deftest is]]))\n'
            '(deftest works (is (= 1 1)))\n')
        env = dict(os.environ, KAOCHA_SUBLIME_STATE_DIR=str(directory / 'stats'))
        run_dir = root / '.dev-loop'
        started = []

        def run(program, *args):
            return subprocess.run([SCRIPT.with_name(program), '--root', str(root), *args],
                                  cwd=root, env=env, capture_output=True, text=True, timeout=540)

        def passing(result):
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            receipt = json.loads(result.stdout)
            self.assertEqual('pass', receipt['status'], receipt)
            self.assertEqual(1, receipt['counts']['assertions'], receipt)
            return receipt

        try:
            up = run('warm-jvm', '--recycle-metaspace-mib', '1')
            self.assertEqual(0, up.returncode, up.stdout + up.stderr)
            old = json.loads(up.stdout)
            started.append(old)
            self.assertEqual('ready', old['status'], old)

            result = run('test-focus', 'sample-test')
            first = passing(result)
            self.assertEqual(old['generation'], first['generation'])
            self.assertIs(first['recycle_due'], True)
            self.assertLess(first['recycle_retire_s'], 10, result.stderr)

            deadline = time.monotonic() + 5
            while True:
                facts = cli.probe_process(old['pid'])
                if not facts['exists'] or facts['zombie']:
                    break
                self.assertLess(time.monotonic(), deadline, facts)
                time.sleep(.05)

            previous = json.loads((run_dir / 'exit.json').read_text())
            retired = json.loads((run_dir / 'session.exited.json').read_text())
            self.assertEqual('recycle-metaspace', previous['reason'])
            self.assertEqual(old['generation'], previous['generation'])
            self.assertEqual((old['generation'], old['pid']), (retired['generation'], retired['pid']))
            self.assertEqual(1, previous['check_count'])
            self.assertEqual(first['metaspace_mib'], previous['metaspace_mib'])

            # Let the replacement stay warm so the third check can use the same generation.
            second = passing(run('test-focus', '--recycle-metaspace-mib', '0', 'sample-test'))
            self.assertNotEqual(old['generation'], second['generation'])
            self.assertEqual(previous, second['previous_exit'])
            self.assertNotIn('recycle_retire_s', second)
            third = passing(run('test-focus', 'sample-test'))
            self.assertEqual(second['generation'], third['generation'])
            self.assertNotIn('previous_exit', third)
        finally:
            for name in ('session.json', 'session.exited.json'):
                path = run_dir / name
                if path.exists():
                    started.append(json.loads(path.read_text()))
            loop = cli.Loop(root, ':test', {})
            for session in started:
                if cli.classify(session, root, listeners=lambda _: ())['owned']:
                    loop.terminate(session['pid'])


class ClassifyTest(Workspace):
    def test_dead_pid_is_stale(self):
        verdict = cli.classify(record(self.root, 4242), self.root,
                               probe=fake_probe(exists=False), listeners=lambda port: set())
        self.assertEqual('stale', verdict['state'])
        self.assertFalse(verdict['owned'])

    def test_zombie_is_stale(self):
        verdict = cli.classify(record(self.root, 4242), self.root,
                               probe=fake_probe(zombie=True, command=marker_command(self.root)),
                               listeners=lambda port: {4242})
        self.assertEqual('stale', verdict['state'])

    def test_unrelated_process_is_stale_and_not_owned(self):
        verdict = cli.classify(record(self.root, 4242), self.root,
                               probe=fake_probe(command='sleep 60'), listeners=lambda port: set())
        self.assertEqual('stale', verdict['state'])
        self.assertFalse(verdict['owned'])

    def test_port_not_owned_by_pid_is_stale(self):
        verdict = cli.classify(record(self.root, 4242), self.root,
                               probe=fake_probe(command=marker_command(self.root)),
                               listeners=lambda port: {9999})
        self.assertEqual('stale', verdict['state'])
        self.assertEqual('port-not-owned', verdict['reason'])

    def test_nobody_on_port_is_stale(self):
        verdict = cli.classify(record(self.root, 4242), self.root,
                               probe=fake_probe(command=marker_command(self.root)),
                               listeners=lambda port: set())
        self.assertEqual('stale', verdict['state'])

    def test_live_owned_process_is_live(self):
        verdict = cli.classify(record(self.root, 4242), self.root,
                               probe=fake_probe(command=marker_command(self.root)),
                               listeners=lambda port: {4242})
        self.assertEqual('live', verdict['state'])
        self.assertTrue(verdict['owned'])

    def test_other_generation_java_on_port_is_not_owned(self):
        verdict = cli.classify(record(self.root, 4242), self.root,
                               probe=fake_probe(command=marker_command(self.root, 'other-gen')),
                               listeners=lambda port: {4242})
        self.assertEqual('stale', verdict['state'])
        self.assertFalse(verdict['owned'])

    def test_record_without_pid_or_port_is_stale(self):
        verdict = cli.classify({'generation': GEN}, self.root,
                               probe=fake_probe(command=marker_command(self.root)),
                               listeners=lambda port: {4242})
        self.assertEqual('stale', verdict['state'])


class ArchiveTest(Workspace):
    def test_archive_never_overwrites(self):
        session_path = self.run_dir / 'session.json'
        clock = lambda: '20261009T000000Z'
        existing = self.run_dir / 'session.stale-77-20261009T000000Z.json'
        existing.write_text('original')
        paths = []
        for i in range(2):
            session_path.write_text(json.dumps({'pid': 77, 'n': i}))
            paths.append(cli.archive_session(self.run_dir, session_path, 77, clock=clock))
        self.assertEqual('original', existing.read_text())
        self.assertEqual(3, len({existing, *paths}))
        self.assertEqual([0, 1], [json.loads(p.read_text())['n'] for p in paths])
        self.assertFalse(session_path.exists())


class TransportTest(Workspace):
    def test_mismatched_request_id_is_refused(self):
        path = self.run_dir / 'transport-x.json'
        path.write_text(json.dumps({'request-id': 'someone-else', 'value': {'status': 'pass'}}))
        with self.assertRaisesRegex(RuntimeError, 'mismatch'):
            cli.read_transport(path, 'mine')

    def test_matching_request_id_returns_value(self):
        path = self.run_dir / 'transport-y.json'
        path.write_text(json.dumps({'request-id': 'mine', 'value': {'status': 'pass'}}))
        self.assertEqual({'status': 'pass'}, cli.read_transport(path, 'mine'))


class StaleRecoveryTest(Workspace):
    """End-to-end through main() with real ps/lsof probes; never needs nREPL."""

    def test_dead_pid_status_archives_and_reports_stopped(self):
        pid = dead_pid()
        self.write_session(record(self.root, pid))
        receipt, code = self.invoke('status')
        self.assertEqual(0, code)
        self.assertEqual('stopped', receipt['status'])
        self.assertEqual('dev-loop.v1', receipt['schema'])
        self.assertEqual(1, len(self.archives()))
        self.assertEqual(str(self.archives()[0]), receipt['stale_record'])
        self.assertFalse((self.run_dir / 'session.json').exists())
        self.assertTrue(Path(receipt['wrapper_receipt']).exists())
        self.assertTrue((self.run_dir / 'last-result.json').exists())

    def test_reused_pid_is_archived_and_never_killed_by_down(self):
        sleeper = subprocess.Popen(['sleep', '60'])
        try:
            self.write_session(record(self.root, sleeper.pid))
            receipt, code = self.invoke('down')
            self.assertEqual(0, code)
            self.assertEqual('stopped', receipt['status'])
            self.assertEqual(str(self.archives()[0]), receipt['stale_record'])
            time.sleep(0.2)
            self.assertIsNone(sleeper.poll(), 'unrelated process must survive down')
        finally:
            sleeper.kill()
            sleeper.wait()

    def test_check_on_stale_record_fails_and_says_run_up(self):
        self.write_session(record(self.root, dead_pid()))
        receipt, code = self.invoke('check', 'sample.core-test')
        self.assertNotEqual(0, code)
        self.assertEqual('unknown', receipt['status'])
        self.assertIn('up', receipt['error'])
        self.assertEqual(1, len(self.archives()))

    def test_no_session_status_is_an_error(self):
        receipt, code = self.invoke('status')
        self.assertEqual(2, code)
        self.assertEqual('unknown', receipt['status'])


class RunnerLifetimeTest(Workspace):
    # INTENT-TEST: LOOP-RECYCLE-METASPACE-048
    def test_recycle_option_reaches_runner(self):
        prop = '-J-Ddev.loop.recycle-metaspace-mib='
        self.assertIn(prop + '300', cli.runner_command(self.root, ':test', GEN))
        self.assertIn(prop + '0', cli.runner_command(self.root, ':test', GEN, recycle_metaspace_mib=0))
        owner = {'pid': 42, 'start': 'start', 'zmx_session': 'zmx', 'tty': 'tty'}

        def spawn(command, **kwargs):
            self.write_session(record(self.root, 123, generation=kwargs['env']['DEV_LOOP_GENERATION']))
            return mock.Mock()

        with mock.patch.object(cli.subprocess, 'Popen', side_effect=spawn) as launch, \
                mock.patch.object(cli.shutil, 'which', return_value='/fake/client'), \
                mock.patch.object(cli.Loop, 'attest'), mock.patch.object(cli, 'session_owner', return_value=owner), \
                mock.patch.object(cli, 'runner_git_facts', return_value={'commit': 'abc', 'status': ''}), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(0, cli.main(['--root', str(self.root), 'up', '--recycle-metaspace-mib', '42']))
        self.assertIn(prop + '42', launch.call_args.args[0])

    # INTENT-TEST: LOOP-RECYCLE-METASPACE-048
    def test_recycle_option_validation(self):
        for command in (['sublime-loop', 'up'], ['test-focus', 'a.core-test'], ['warm-jvm']):
            for value in ('-1', str(2**63), '1.5'):
                with self.subTest(command=command, value=value):
                    result = subprocess.run([SCRIPT.with_name(command[0]), '--root', str(self.root),
                                             '--recycle-metaspace-mib', value, *command[1:]],
                                            capture_output=True, text=True, timeout=15)
                    self.assertEqual(2, result.returncode)
                    self.assertIn('--recycle-metaspace-mib must be a whole number', result.stderr)
                    self.assertFalse((self.run_dir / 'lock').exists())
        self.assertEqual(2**63 - 1, cli.parse(
            ['up', '--recycle-metaspace-mib', str(2**63 - 1)]).recycle_metaspace_mib)

    # INTENT-TEST: LOOP-RECYCLE-METASPACE-048
    # INTENT-TEST: LOOP-RECYCLE-REPLY-049
    def test_recycle_receipt_is_on_first_check_and_sampling_follows_reply(self):
        loop = cli.Loop(self.root, ':test', {})
        previous = {'reason': 'recycle-metaspace', 'metaspace_mib': 312, 'check_count': 140}
        session = dict(record(self.root, 123), previous_exit=previous, recycle_metaspace_mib=300)
        self.write_session(session)
        with mock.patch.object(loop, 'load_session',
                               side_effect=lambda: (json.loads(loop.session_path.read_text()), None)), \
                mock.patch.object(loop, 'check', side_effect=lambda *args: {'status': 'pass'}), \
                mock.patch.object(loop, 'evaluate') as evaluate:
            self.assertEqual(previous, loop.command('check', ['a.core-test'])['previous_exit'])
            self.assertNotIn('previous_exit', loop.command('check', ['a.core-test']))
        evaluate.assert_not_called()

    # INTENT-TEST: LOOP-RECYCLE-REPLY-049
    def test_recycle_requires_a_signal_from_the_final_reply(self):
        loop = cli.Loop(self.root, ':test', {})
        session = dict(record(self.root, 123), recycle_metaspace_mib=300,
                       environment=cli.environment_fingerprint(self.root, ':test'))
        for signals in [(True, False), (False, True), (False, False)]:
            with self.subTest(signals=signals):
                runs = [
                    (dict(status=status, stage='probe', counts={'assertions': 2},
                          **{'test-timings': []}, **({'recycle_due': True, 'metaspace_mib': 302}
                                                    if signal else {})), 'same', 'same', True)
                    for status, signal in zip(('fail', 'pass'), signals)
                ]
                # Each check run advances the clock by 12 s and retirement takes 0.125 s.
                with mock.patch.object(loop, 'load_session', return_value=(session, None)), \
                        mock.patch.object(loop, 'run_once', side_effect=runs) as run, \
                        mock.patch.object(loop, 'evaluate') as evaluate, \
                        mock.patch.object(loop, 'clock',
                                          side_effect=lambda: 12 * run.call_count + 0.125 * evaluate.call_count):
                    receipt = loop.command('check', ['a.core-test'], {'repeat': 2})
                self.assertEqual(2, run.call_count)
                self.assertEqual(2, receipt['repeat']['runs'])
                self.assertEqual(signals[-1], receipt.get('recycle_due', False))
                if signals[-1]:
                    self.assertEqual(302, receipt['metaspace_mib'])
                    self.assertEqual(0.125, receipt['recycle_retire_s'])
                    evaluate.assert_called_once_with(
                        session, '(' + cli.RUNNER_NS + '/recycle-after-check!)', timeout=10, margin=0)
                else:
                    evaluate.assert_not_called()
                    self.assertNotIn('metaspace_mib', receipt)
                    self.assertNotIn('recycle_retire_s', receipt)

    # INTENT-TEST: LOOP-RECYCLE-REPLY-049
    def test_recycle_transport_failure_keeps_receipt(self):
        loop = cli.Loop(self.root, ':test', {})
        session = dict(record(self.root, 123), recycle_metaspace_mib=300)
        receipt = {'status': 'pass', 'counts': {'assertions': 2}, 'recycle_due': True, 'metaspace_mib': 302}
        for error in (cli.Unverified('identity unavailable', {}), subprocess.TimeoutExpired('eval', 1)):
            with self.subTest(error=error), \
                    mock.patch.object(loop, 'load_session', return_value=(session, None)), \
                    mock.patch.object(loop, 'check', return_value=receipt.copy()), \
                    mock.patch.object(loop, 'evaluate', side_effect=error), \
                    mock.patch.object(loop, 'clock', side_effect=[0, 0.25]), redirect_stderr(io.StringIO()):
                self.assertEqual(dict(receipt, recycle_retire_s=0.25), loop.command('check', ['a.core-test']))

    # INTENT-TEST: LOOP-RECYCLE-METASPACE-048
    def test_recycle_timeout_warns_once_and_keeps_receipt(self):
        loop = cli.Loop(self.root, ':test', {})
        session = record(self.root, 123)
        receipt = {'status': 'pass', 'recycle_due': True}
        for exit_recorded in (False, True):
            with self.subTest(exit_recorded=exit_recorded):
                if exit_recorded:
                    (self.run_dir / 'exit.json').write_text(json.dumps(
                        {'generation': GEN, 'reason': 'recycle-metaspace'}))
                with mock.patch.object(loop, 'load_session', return_value=(session, None)), \
                        mock.patch.object(loop, 'check', return_value=receipt.copy()), \
                        mock.patch.object(cli.subprocess, 'run',
                                          side_effect=subprocess.TimeoutExpired('eval', 10)) as client, \
                        mock.patch.object(loop, 'clock', side_effect=[0, 10]), \
                        redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(dict(receipt, recycle_retire_s=10), loop.command('check', ['a.core-test']))
                self.assertEqual(10, client.call_args.kwargs['timeout'])
                command = client.call_args.args[0]
                self.assertEqual('10000', command[command.index('--timeout') + 1])
                self.assertEqual(1, len(stderr.getvalue().splitlines()))
                self.assertIn('timed out after 10s', stderr.getvalue())

    # INTENT-TEST: LOOP-RECYCLE-REPLY-049
    def test_recycle_notice_updates_only_current_clean_session(self):
        loop = cli.Loop(self.root, ':test', {})
        previous = {'reason': 'recycle-metaspace', 'metaspace_mib': 312, 'check_count': 140}
        session = dict(record(self.root, 123), previous_exit=previous)
        for action in ('pass', 'fail', 'taint', 'move', 'replace'):
            with self.subTest(action=action):
                loop.taint.unlink(missing_ok=True)
                self.write_session(session)
                updated = dict(session, runner_update='keep')
                if action == 'replace':
                    updated['generation'] = 'different-generation'

                def finish_check(*args):
                    self.write_session(updated)
                    if action == 'taint':
                        loop.taint.touch()
                    if action == 'move':
                        loop.session_path.replace(loop.run / 'session.exited.json')
                    return {'status': 'fail' if action == 'fail' else 'pass'}

                with mock.patch.object(loop, 'load_session', return_value=(session, None)), \
                        mock.patch.object(loop, 'check', side_effect=finish_check):
                    receipt = loop.command('check', ['a.core-test'])
                self.assertEqual(previous, receipt['previous_exit'])
                if action == 'move':
                    self.assertFalse(loop.session_path.exists())
                else:
                    if action == 'pass':
                        del updated['previous_exit']
                    self.assertEqual(updated, json.loads(loop.session_path.read_text()))

    # INTENT-TEST: LOOP-RUNNER-LIFETIME-023
    # INTENT-TEST: LOOP-IDLE-USAGE-029
    # INTENT-TEST: LOOP-IDLE-RESET-033
    def test_idle_minutes_reaches_the_runner(self):
        self.assertIn('-J-Ddev.loop.idle-minutes=0',
                      cli.runner_command(self.root, ':test', GEN, idle_minutes=0))
        self.assertIn('-J-Ddev.loop.idle-minutes=15', cli.runner_command(self.root, ':test', GEN))

        def spawn(command, **kwargs):
            self.write_session(record(self.root, 123, generation=kwargs['env']['DEV_LOOP_GENERATION']))
            return mock.Mock()

        owner = {'pid': 42, 'start': 'start', 'zmx_session': 'zmx', 'tty': 'tty'}
        with mock.patch.object(cli.subprocess, 'Popen', side_effect=spawn) as launch, \
                mock.patch.object(cli.shutil, 'which', return_value='/fake/client'), \
                mock.patch.object(cli.Loop, 'attest'), \
                mock.patch.object(cli, 'session_owner', return_value=owner):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(['--root', str(self.root), 'up', '--idle-minutes', '0'])
            receipt = json.loads(out.getvalue())
        self.assertIn('This warm JVM has no idle timer (--idle-minutes 0).', err.getvalue())
        self.assertIn('A single check is stopped after 15 minutes.', err.getvalue())
        self.assertIn('-J-Ddev.loop.idle-minutes=0', launch.call_args.args[0])
        self.assertEqual(('ready', 0, owner), (receipt['status'], code, receipt['owner']))
        session = json.loads((self.run_dir / 'session.json').read_text())
        self.assertEqual(owner, session['owner'])
        self.assertEqual(15, cli.parse(['up']).idle_minutes)

    # INTENT-TEST: LOOP-RUN-LIMIT-034
    def test_run_limit_launch_option(self):
        self.assertIn('-J-Ddev.loop.max-check-minutes=15',
                      cli.runner_command(self.root, ':test', GEN))
        self.assertIn('-J-Ddev.loop.max-check-minutes=0',
                      cli.runner_command(self.root, ':test', GEN, max_check_minutes=0))
        self.assertEqual(3, cli.parse(['up', '--max-check-minutes', '3']).max_check_minutes)

    # INTENT-TEST: LOOP-RUN-LIMIT-034
    def test_run_limit_returns_typed_receipt_and_retires_its_generation(self):
        session = dict(record(self.root, dead_pid()), max_check_minutes=15,
                       environment=cli.environment_fingerprint(self.root, ':test'))
        self.write_session(session)
        error = 'check exceeded 15 minutes: stopped; runner restarted (running: sample.core-test)'
        exit_receipt = dict(status='unknown', stage='run-limit', cause='timeout', reason='run-limit',
                            exit=2, generation=GEN, running=['sample.core-test'], error=error,
                            max_check_minutes=15, at='2026-11-29T06:16:00Z')

        def dropped_transport(*args, budget):
            self.assertEqual(905, budget['seconds'])
            (self.run_dir / 'exit.json').write_text(json.dumps(exit_receipt))
            raise cli.NoReceipt('socket closed')

        with mock.patch.object(cli.Loop, 'load_session', return_value=(session, None)), \
                mock.patch.object(cli.Loop, 'evaluate', side_effect=dropped_transport):
            receipt, code = self.invoke('check', 'sample.core-test')
        self.assertEqual((2, 'unknown', 'run-limit', 'timeout', error),
                         (code, receipt['status'], receipt['stage'], receipt['cause'], receipt['error']))
        self.assertIn(error, cli.render_check(receipt))
        status, code = self.invoke('status')
        self.assertEqual((0, 'stopped', exit_receipt), (code, status['status'], status['previous_exit']))
        self.assertFalse((self.run_dir / 'session.json').exists())
        self.assertEqual(session, json.loads((self.run_dir / 'session.exited.json').read_text()))

    # INTENT-TEST: LOOP-RUN-LIMIT-034
    def test_run_limit_takes_precedence_over_an_earlier_repeat_failure(self):
        loop = cli.Loop(self.root, ':test', {})
        failure = {'status': 'fail', 'stage': 'probe', 'test-timings': []}
        timeout = {'status': 'unknown', 'stage': 'run-limit', 'cause': 'timeout'}
        with mock.patch.object(loop, 'run_once', side_effect=[
                (failure, 'fingerprint', 'fingerprint', True),
                (timeout, 'fingerprint', 'fingerprint', False)]):
            receipt, _ = loop.repeat({}, ['sample.core-test'], 3, False, 5)
        self.assertEqual(('unknown', 'run-limit', 'timeout', 'incomplete', 2),
                         (receipt['status'], receipt['stage'], receipt['cause'],
                          receipt['repeat']['verdict'], receipt['repeat']['runs']))

    # INTENT-TEST: LOOP-IDLE-USAGE-029
    def test_invalid_idle_minutes_are_refused_before_boot(self):
        for value in ('-1', str(2**63), '1.5'):
            with self.subTest(value=value):
                result = subprocess.run([SCRIPT.with_name('warm-jvm'), '--root', str(self.root),
                                         '--idle-minutes', value], capture_output=True, text=True, timeout=15)
                self.assertEqual(2, result.returncode)
                self.assertIn('usage:', result.stderr.lower())
                self.assertIn('--idle-minutes', result.stderr)
                self.assertNotIn('Traceback', result.stderr)
                self.assertEqual(('dev-loop.v1', 'unknown'),
                                 tuple(json.loads(result.stdout)[key] for key in ('schema', 'status')))
                self.assertFalse((self.run_dir / 'lock').exists())
        self.assertEqual(2**63 - 1, cli.parse(['up', '--idle-minutes', str(2**63 - 1)]).idle_minutes)

    def write_previous_exit(self, generation=GEN):
        previous = {'reason': 'idle-ttl', 'generation': generation, 'idle_s': 3600, 'at': '2026-11-29T06:00:00Z'}
        (self.run_dir / 'exit.json').write_text(json.dumps(previous))
        (self.run_dir / 'session.exited.json').write_text(json.dumps(record(self.root, 123)))
        return previous

    # INTENT-TEST: LOOP-RUNNER-LIFETIME-023
    def test_previous_exit_appears_in_status(self):
        previous = self.write_previous_exit()
        receipt, code = self.invoke('status')
        self.assertEqual(('stopped', 0, previous),
                         (receipt['status'], code, receipt.get('previous_exit')))
        owner = {'pid': 42}
        session = dict(record(self.root, 123, generation='new-generation'), owner=owner)
        self.write_session(session)
        with mock.patch.object(cli.Loop, 'load_session', return_value=(session, None)):
            receipt, code = self.invoke('status')
        self.assertEqual(('ready', 0, None, owner),
                         (receipt['status'], code, receipt.get('previous_exit'), receipt.get('owner')))

    # INTENT-TEST: LOOP-RUNNER-LIFETIME-023
    def test_mismatched_exit_is_never_current(self):
        self.write_previous_exit('not-the-last-session')
        receipt, code = self.invoke('status')
        self.assertEqual(('unknown', 2, None), (receipt['status'], code, receipt.get('previous_exit')))

    # INTENT-TEST: LOOP-RUNNER-LIFETIME-023
    def test_new_boot_archives_the_exit_and_does_not_report_it_as_current(self):
        previous = self.write_previous_exit()

        def spawn(command, **kwargs):
            self.write_session(record(self.root, 123, generation=kwargs['env']['DEV_LOOP_GENERATION']))
            return mock.Mock()

        with mock.patch.object(cli.subprocess, 'Popen', side_effect=spawn), \
                mock.patch.object(cli.shutil, 'which', return_value='/fake/client'), \
                mock.patch.object(cli.Loop, 'attest'), \
                mock.patch.object(cli, 'session_owner', return_value=None):
            receipt, code = self.invoke('up')
        self.assertEqual(('ready', 0, None), (receipt['status'], code, receipt.get('previous_exit')))
        self.assertFalse((self.run_dir / 'exit.json').exists())
        self.assertEqual(previous, json.loads((self.run_dir / f'exit-{GEN}.json').read_text()))

    # INTENT-TEST: LOOP-RUNNER-LIFETIME-023
    def test_previous_exit_cannot_mask_a_boot_failure(self):
        self.write_previous_exit()
        launcher = mock.Mock()
        launcher.poll.return_value = 17
        with mock.patch.object(cli.subprocess, 'Popen', return_value=launcher), \
                mock.patch.object(cli.shutil, 'which', return_value='/fake-client'), \
                mock.patch.object(cli, 'session_owner', return_value=None):
            receipt, code = self.invoke('up')
        self.assertEqual(('failed', 1, 17), (receipt['status'], code, receipt.get('boot_exit')))

    # INTENT-TEST: LOOP-RUNNER-LIFETIME-023
    def test_owner_probe_tolerates_a_single_token_or_empty_output(self):
        for output in ('?', ''):
            with mock.patch.object(cli.subprocess, 'check_output', return_value=output):
                self.assertIsNone(cli.session_owner())

    # INTENT-TEST: LOOP-RUNNER-LIFETIME-023
    def test_attestation_uses_read_only_identity(self):
        loop = cli.Loop(self.root, ':test', {})
        session = record(self.root, 123)
        with mock.patch.object(loop, 'evaluate', return_value=session) as evaluate:
            loop.attest(session)
        self.assertEqual(cli.RUNNER_NS + '/identity-data', evaluate.call_args.args[1])

    # INTENT-TEST: LOOP-RUNNER-LIFETIME-023
    def test_cli_record_lock_is_in_the_runner_state_dir(self):
        lock_paths = []
        real = {name: getattr(cli.fcntl, name) for name in ('flock', 'lockf')}

        def capture(name):
            def lock_call(lock, operation):
                lock_paths.append(Path(lock.name))
                return real[name](lock, operation)
            return lock_call

        # macOS takes flock alone (LOOP-MAC-LOCK-037), Linux both: every call must name the state-dir lock.
        with mock.patch.object(cli.fcntl, 'flock', side_effect=capture('flock')), \
                mock.patch.object(cli.fcntl, 'lockf', side_effect=capture('lockf')):
            self.invoke('status')
        self.assertTrue(lock_paths)
        self.assertEqual({self.run_dir / 'lock'}, set(lock_paths))


class FingerprintTest(Workspace):
    def test_environment_includes_library_sources_from_script_location(self):
        library = cli.LIBRARY
        self.assertEqual(SCRIPT.parent.parent, library)
        before = cli.environment_fingerprint(self.root)
        (self.root / 'tests.edn').write_text('{}')
        self.assertNotEqual(before, cli.environment_fingerprint(self.root))


class LaunchCommandTest(Workspace):
    def test_library_alias_is_injected_last_with_absolute_library_path(self):
        command = cli.runner_command(self.root, ':test:dev', GEN)
        self.assertEqual('-M:test:dev' + cli.LIBRARY_ALIAS, command[-1])
        sdeps = command[command.index('-Sdeps') + 1]
        self.assertIn('{:local/root ' + json.dumps(str(cli.LIBRARY)) + '}', sdeps)
        self.assertTrue(cli.LIBRARY.is_absolute())
        self.assertIn('"-m" "kaocha-sublime.runner"', sdeps)
        for name, _ in cli.RUNNER_DEPS:
            self.assertIn(name, sdeps)
        self.assertIn('-J' + cli.GENERATION_PROP + GEN, command)

    def test_default_aliases_add_optional_repo_sublime_alias(self):
        self.assertEqual(':test', cli.default_aliases(self.root))
        (self.root / 'deps.edn').write_text('{:aliases\n {:test {}\n  :sublime {:extra-paths ["dev"]}}}')
        self.assertEqual(':test:sublime', cli.default_aliases(self.root))

    def test_malformed_aliases_are_refused(self):
        with self.assertRaisesRegex(RuntimeError, '--aliases'):
            cli.main(['--root', str(self.root), '--aliases', 'test', 'status'])


def git_repo_with_project(base, name='proj'):
    """A git repository at `base` holding the Clojure project `<base>/<name>`."""
    subprocess.run(['git', 'init', '-q', str(base)], check=True)
    project = base / name
    project.mkdir()
    (project / 'deps.edn').write_text('{}')
    return project


@unittest.skipUnless(shutil.which('git'), 'git is required')
class RootResolutionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()
        self.project = git_repo_with_project(self.base)

    def tearDown(self):
        self.tmp.cleanup()

    def test_relative_root_resolves_from_the_checkout_top(self):
        self.assertEqual(self.project, cli.resolve_root('proj', self.base))

    def test_relative_root_resolves_from_inside_the_project_itself(self):
        # 2026-10-20: `--root reddit-scraper` run from inside reddit-scraper/ resolved
        # reddit-scraper/reddit-scraper and failed.
        self.assertEqual(self.project, cli.resolve_root('proj', self.project))

    def test_relative_root_resolves_from_a_sibling_directory(self):
        other = self.base / 'other'
        other.mkdir()
        self.assertEqual(self.project, cli.resolve_root('proj', other))

    def test_dot_and_absolute_roots_are_taken_as_given(self):
        self.assertEqual(self.project, cli.resolve_root('.', self.project))
        self.assertEqual(self.project, cli.resolve_root(str(self.project), self.base))

    def test_unknown_root_names_every_path_tried(self):
        with self.assertRaisesRegex(RuntimeError, 'not a Clojure project root') as caught:
            cli.resolve_root('nope', self.project)
        self.assertIn(str(self.project / 'nope'), str(caught.exception))
        self.assertIn(str(self.base / 'nope'), str(caught.exception))

    def test_outside_git_only_the_working_directory_counts(self):
        with tempfile.TemporaryDirectory() as plain:
            plain = Path(plain).resolve()
            (plain / 'deps.edn').write_text('{}')
            self.assertEqual(plain, cli.resolve_root('.', plain))
            with self.assertRaisesRegex(RuntimeError, 'not a Clojure project root'):
                cli.resolve_root('proj', plain)


class FailureSummaryTest(Workspace):
    def events(self, *lines):
        path = self.run_dir / 'run.events'
        path.write_text('\n'.join(lines) + '\n')
        return path

    def event(self, line_kind, **fields):
        return line_kind + ' ' + json.dumps(fields)

    def test_first_failures_are_lifted_with_their_location_and_values(self):
        path = self.events(
            self.event('RUN-START', v=1),
            self.event('FAIL', kind='fail', test='a.core-test/adds', file='test/a/core_test.clj', line=12,
                       expr='(= 3 (add 1 1))', expected='(= 3 (add 1 1))', actual='(not (= 3 2))',
                       context='small numbers'),
            self.event('FAIL', kind='error', test='a.core-test/reads', file='test/a/core_test.clj', line=20,
                       expr='(read! x)', actual='java.lang.NullPointerException: x is null', context=''),
            self.event('RUN-DONE', fail=1, error=1))
        failures = cli.failure_summary(path)
        self.assertEqual(2, len(failures))
        self.assertEqual({'kind': 'fail', 'test': 'a.core-test/adds', 'at': 'test/a/core_test.clj:12',
                          'expr': '(= 3 (add 1 1))', 'expected': '(= 3 (add 1 1))',
                          'actual': '(not (= 3 2))', 'context': 'small numbers'}, failures[0])
        self.assertEqual('a.core-test/reads', failures[1]['test'])
        self.assertNotIn('context', failures[1], 'blank fields are left out')

    def test_the_summary_is_bounded(self):
        lines = [self.event('FAIL', kind='fail', test='t/n' + str(i), actual='x' * 5000) for i in range(9)]
        failures = cli.failure_summary(self.events(*lines))
        self.assertEqual(cli.FAILURE_LIMIT, len(failures))
        self.assertLessEqual(len(failures[0]['actual']), cli.FIELD_LIMIT + 1)

    def test_missing_or_unreadable_events_give_no_summary(self):
        self.assertEqual([], cli.failure_summary(self.run_dir / 'absent.events'))
        self.assertEqual([], cli.failure_summary(None))
        self.assertEqual([], cli.failure_summary(self.events('FAIL {not json')))


class TestFocusRootTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which('git'), 'git is required')
    def test_a_wrong_root_is_refused_without_a_cold_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            git_repo_with_project(base)
            done = subprocess.run([str(SCRIPT.parent / 'test-focus'), '--root', 'nope', 'a.core-test'],
                                  cwd=base, capture_output=True, text=True, timeout=60)
            self.assertEqual(2, done.returncode)
            self.assertNotIn('COLD START', done.stderr)
            self.assertIn('not a Clojure project root', done.stdout)
            self.assertFalse((base / 'nope').exists())


class CheckTargetTest(Workspace):
    """check accepts namespaces and ns/test-var targets; failures come from the runner."""

    def loop(self, value):
        loop = cli.Loop(self.root, ':test', {}, False)
        session = dict(record(self.root, os.getpid()), aliases=':test',
                       environment=cli.environment_fingerprint(self.root))
        loop.load_session = lambda: (session, None)
        self.sent = []
        loop.evaluate = lambda session, expression, budget=None: self.sent.append(expression) or dict(value)
        return loop

    def test_namespace_and_var_targets_are_accepted(self):
        for name in ('a.core-test', 'a.core-test/adds', 'a.core-test/odd-name?', 'a.b_c-test/x->y!*',
                     "a.core-test/prime'"):
            self.assertTrue(cli.valid_target(name), name)
        for name in ('a.core-test/', '/adds', 'a.core-test/x/y', '9a.core-test', 'a.core-test/x y', '(evil)'):
            self.assertFalse(cli.valid_target(name), name)

    def test_var_targets_reach_the_runner_unchanged(self):
        loop = self.loop({'status': 'pass', 'counts': {'tests': 1}})
        receipt = loop.command('check', ['a.core-test/adds', 'b.db-test'])
        self.assertEqual('pass', receipt['status'])
        self.assertIn('["a.core-test/adds", "b.db-test"]', self.sent[0])
        self.assertEqual(['a.core-test/adds', 'b.db-test'], receipt['checks'])

    def test_a_malformed_target_is_refused_before_the_runner(self):
        with self.assertRaisesRegex(RuntimeError, 'test namespaces or test vars'):
            self.loop({}).command('check', ['a.core-test/x y'])
        self.assertEqual([], self.sent)

    def test_a_missing_var_refusal_leaves_the_runner_untainted(self):
        loop = self.loop({'status': 'fail', 'stage': 'focus', 'error': 'no such test var: a.core-test/nope'})
        receipt = loop.command('check', ['a.core-test/nope'])
        self.assertEqual('focus', receipt['stage'])
        self.assertFalse(loop.taint.exists(), 'a typo must not cost a cold restart')

    def test_a_reload_failure_still_taints(self):
        loop = self.loop({'status': 'fail', 'stage': 'reload', 'error': 'Syntax error'})
        loop.command('check', ['a.core-test'])
        self.assertTrue(loop.taint.exists())

    def test_runner_failures_are_kept_and_the_events_fallback_is_not_used(self):
        events = self.run_dir / 'run.events'
        events.write_text('FAIL ' + json.dumps({'kind': 'fail', 'test': 'from/events'}) + '\n')
        runner_failures = [{'kind': 'fail', 'test': 'a.core-test/adds', 'message': 'm', 'output': 'hi\n'}]
        receipt = self.loop({'status': 'fail', 'counts': {'tests': 1}, 'events': str(events),
                             'failures': runner_failures, 'failures-omitted': 0}).command('check', ['a.core-test'])
        self.assertEqual(runner_failures, receipt['failures'])

    def test_an_older_runner_without_failures_falls_back_to_the_events_file(self):
        events = self.run_dir / 'run.events'
        events.write_text('FAIL ' + json.dumps({'kind': 'fail', 'test': 'from/events'}) + '\n')
        receipt = self.loop({'status': 'fail', 'counts': {'tests': 1}, 'events': str(events)}).command(
            'check', ['a.core-test'])
        self.assertEqual('from/events', receipt['failures'][0]['test'])


class RenderFailuresTest(unittest.TestCase):
    RECEIPT = {'status': 'fail', 'stage': 'probe', 'path': '/r/run.edn',
               'counts': {'tests': 4, 'fail': 1, 'error': 1},
               'failures': [{'kind': 'fail', 'test': 'demo.core-test/adds-wrong', 'at': 'test/demo/core_test.clj:12',
                             'message': 'maps should match', 'context': 'small numbers',
                             'expr': '(= {:a 1} {:a 2})', 'expected': '{:a 1}', 'actual': '{:a 2}',
                             'output': '\n'.join('line %d' % i for i in range(8)) + '\n'},
                            {'kind': 'error', 'test': 'demo.core-test/throws', 'at': 'test/demo/core_test.clj:16',
                             'actual': 'clojure.lang.ExceptionInfo: boom\n  multi\n  line'}],
               'failures-omitted': 3}

    def test_each_failure_gets_a_readable_stanza(self):
        text = cli.render_failures(self.RECEIPT)
        self.assertIn('test-focus: FAIL -- 4 tests, 1 fail, 1 error', text)
        self.assertIn('FAIL demo.core-test/adds-wrong  test/demo/core_test.clj:12', text)
        self.assertIn('  message:  maps should match', text)
        self.assertIn('  expected: {:a 1}', text)
        self.assertIn('  actual:   {:a 2}', text)
        self.assertIn('ERROR demo.core-test/throws  test/demo/core_test.clj:16', text)
        self.assertIn('  actual:   clojure.lang.ExceptionInfo: boom multi line', text, 'values are one-liners')
        self.assertIn('(last 5 of 8 lines)', text)
        self.assertIn('    | line 7', text)
        self.assertNotIn('| line 2', text)
        self.assertIn('3 more failures not shown; see the Kaocha receipt at /r/run.edn', text)

    def test_a_refusal_without_failures_shows_its_error(self):
        text = cli.render_failures({'status': 'fail', 'stage': 'focus', 'error': 'no such test var: a/b'})
        self.assertEqual('test-focus: FAIL at stage focus: no such test var: a/b\n', text)

    def test_a_pass_renders_nothing(self):
        self.assertEqual('', cli.render_failures({'status': 'pass', 'counts': {'tests': 1}}))


class TestFocusBlockTest(unittest.TestCase):
    """test-focus: stdout is exactly the JSON receipt; the readable block follows it on stderr."""

    def test_the_block_goes_to_stderr_after_the_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / 'bin'
            bin_dir.mkdir()
            (bin_dir / 'test-focus').write_text((SCRIPT.parent / 'test-focus').read_text())
            fake = bin_dir / 'sublime-loop'
            fake.write_text('#!/usr/bin/env bash\n'
                            'for a in "$@"; do last=$a; done\n'
                            'case " $* " in\n'
                            '  *" status "*) echo \'{"status": "ready"}\' ;;\n'
                            '  *" check "*) echo \'{"status": "fail"}\'; echo "FAIL a.core-test/adds" >&2; exit 1 ;;\n'
                            'esac\n')
            for f in (fake, bin_dir / 'test-focus'):
                f.chmod(0o755)
            focus = str(bin_dir / 'test-focus')
            alone = subprocess.run([focus, '--root', '.', 'a.core-test/adds'], capture_output=True, text=True, timeout=30)
            self.assertEqual(1, alone.returncode)
            self.assertEqual('{"status": "fail"}\n', alone.stdout, 'stdout carries exactly one receipt')
            self.assertEqual('FAIL a.core-test/adds\n', alone.stderr)
            merged = subprocess.run(['bash', '-c', '"$0" --root . a.core-test/adds 2>&1', focus],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual('{"status": "fail"}\nFAIL a.core-test/adds\n', merged.stdout,
                             'the block is the last thing on screen, after the long JSON line')


if __name__ == '__main__':
    unittest.main()


class UpAliasTest(Workspace):
    """`up` must not report ready for a live session started with other aliases."""

    def loop(self, aliases, explicit):
        loop = cli.Loop(self.root, aliases, {}, explicit)
        live = dict(record(self.root, os.getpid()), aliases=':test')
        loop.load_session = lambda: (live, None)
        return loop

    def test_up_refuses_a_live_session_with_different_explicit_aliases(self):
        with self.assertRaisesRegex(RuntimeError, r'aliases :test -> :standalone:test.*down then up'):
            self.loop(':standalone:test', True).command('up', [])

    def test_up_reuses_a_live_session_with_matching_aliases(self):
        receipt = self.loop(':test', True).command('up', [])
        self.assertEqual('ready', receipt['status'])

    def test_up_without_explicit_aliases_reuses_the_live_session(self):
        receipt = self.loop(':test', False).command('up', [])
        self.assertEqual('ready', receipt['status'])


# ---------------------------------------------------------------- ks-buf: a failed boot is definite

class BootFailedTest(Workspace):
    """A JVM process that exits before it records a session is a failure with its cause."""

    def boot_with(self, script):
        fake = self.root / 'fake-clojure'
        fake.write_text('#!/bin/sh\n' + script)
        fake.chmod(0o755)
        with mock.patch.object(cli, 'runner_command', lambda *a, **k: [str(fake)]), \
                mock.patch.object(cli.shutil, 'which', lambda name: '/usr/bin/' + name):
            return self.invoke('up')

    # INTENT-TEST: LOOP-BOOT-FAILED-019
    def test_a_classpath_failure_is_a_definite_failure_with_its_cause(self):
        receipt, code = self.boot_with(
            'echo "WARNING: abs already refers to: #\'clojure.core/abs"\n'
            'echo "Error building classpath. Local lib genek/logging not found: /x/logging"\n'
            'exit 1\n')
        self.assertEqual('failed', receipt['status'])
        self.assertEqual('boot', receipt['stage'])
        self.assertEqual('classpath', receipt['cause'])
        self.assertEqual('Error building classpath. Local lib genek/logging not found: /x/logging',
                         receipt['error_detail'])
        self.assertEqual(1, receipt['boot_exit'])
        self.assertEqual(str(self.run_dir / 'boot.log'), receipt['boot_log'])
        self.assertEqual(1, code)

    # INTENT-TEST: LOOP-BOOT-FAILED-019
    def test_a_launcher_that_exits_after_the_classpath_is_an_exited_failure(self):
        receipt, code = self.boot_with('echo "Exception in thread main: ' + 'x' * 2000 + '"\nexit 3\n')
        self.assertEqual('failed', receipt['status'])
        self.assertEqual('exited', receipt['cause'])
        self.assertEqual(3, receipt['boot_exit'])
        self.assertTrue(receipt['error_detail'].startswith('Exception in thread main'))
        self.assertLessEqual(len(receipt['error_detail']), 500)
        self.assertEqual(1, code)
        receipt, _ = self.boot_with('exit 1\n')
        self.assertEqual('failed', receipt['status'])
        self.assertEqual('', receipt['error_detail'])

    # INTENT-TEST: LOOP-BOOT-FAILED-019
    def test_a_failed_boot_names_the_actionable_line_and_its_context(self):
        cases = [
            # A WARNING line that mentions error never wins (case-insensitive).
            ('echo "warning: an error-prone default"\necho "Error building classpath. Could not find artifact x:y:jar:1"\nexit 1\n',
             'Error building classpath. Could not find artifact x:y:jar:1', 'classpath', 1),
            # A Clojure header carries its cause on the next line.
            ('echo "Execution error (FileNotFoundException) at user/eval1 (REPL:1)."\n'
             'echo "Could not locate foo/bar__init.class, foo/bar.clj or foo/bar.cljc on classpath."\n'
             'echo "Full report at:"\necho "/tmp/clojure-1.edn"\nexit 1\n',
             'Execution error (FileNotFoundException) at user/eval1 (REPL:1). | Could not locate foo/bar__init.class, '
             'foo/bar.clj or foo/bar.cljc on classpath.', 'exited', 1),
            # The JVM's generic line carries its cause on the line before.
            ('echo "Unrecognized VM option \'Xfoo\'"\necho "Error: Could not create the Java Virtual Machine."\nexit 1\n',
             "Unrecognized VM option 'Xfoo' | Error: Could not create the Java Virtual Machine.", 'exited', 1),
            # A Java class name is a match (camelCase, no word boundary).
            ('echo "starting"\necho "java.lang.OutOfMemoryError: Java heap space"\necho "\tat foo.bar(baz.java:1)"\nexit 1\n',
             'java.lang.OutOfMemoryError: Java heap space', 'exited', 1),
            # No line names an error: the last nonblank line.
            ('echo "first"\necho "the last words"\nexit 4\n', 'the last words', 'exited', 4),
            # Killed by a signal.
            ('kill -9 $$\n', '', 'killed', -9),
        ]
        for script, detail, cause, rc in cases:
            receipt, code = self.boot_with(script)
            self.assertEqual('failed', receipt['status'], script)
            self.assertEqual(detail, receipt['error_detail'], script)
            self.assertEqual(cause, receipt['cause'], script)
            self.assertEqual(rc, receipt['boot_exit'], script)
            self.assertEqual(1, code, 'a definite failure exits 1, never 2')
            self.assertIsInstance(receipt['error_context'], list)
            self.assertLessEqual(len(receipt['error_context']), 5)
        receipt, _ = self.boot_with('echo "Execution error at x."\necho "cause line"\necho "after"\nexit 1\n')
        self.assertEqual(['Execution error at x.', 'cause line', 'after'], receipt['error_context'])

    # INTENT-TEST: LOOP-BOOT-FAILED-019
    # INTENT-TEST: LOOP-BOOT-RECHECK-031
    def test_a_session_published_as_the_process_exits_is_not_a_failed_boot(self):
        loop = cli.Loop(self.root, ':test', {})
        loop.load_session = lambda: (None, None)
        process = mock.Mock()
        def spawn(command, **kwargs):
            gen = kwargs['env']['DEV_LOOP_GENERATION']
            # The session appears only after the first exists() check, as the process exits.
            def poll():
                self.write_session(dict(record(self.root, 123, generation=gen)))
                return 0
            process.poll.side_effect = poll
            return process
        with mock.patch.object(cli, 'session_owner', return_value={}), \
                mock.patch.object(cli.subprocess, 'Popen', side_effect=spawn), \
                mock.patch.object(cli.shutil, 'which', return_value='/fake/client'), \
                mock.patch.object(loop, 'attest'), mock.patch.object(loop, 'sleep') as sleep:
            session, _ = loop.boot()
        self.assertEqual(123, session['pid'])
        sleep.assert_called_once()
        self.assertGreater(sleep.call_args.args[0], 0)


class BootBudgetTest(Workspace):
    def boot_with_load(self, per_core, *, publish_at=None, publish_generation=None,
                       exit_at=None, waits=None, signals=None, log_text='', args=(),
                       partial_at=None, finish_partial=True):
        loop = cli.Loop(self.root, ':test', {})
        now = 0.0
        process = mock.Mock(pid=123, returncode=7)
        process.wait.side_effect = waits
        generation = None

        partial = False

        def poll():
            nonlocal partial
            if partial_at is not None and now >= partial_at and not partial:
                loop.session_path.write_text('{')
                partial = True
            if publish_at is not None and now >= publish_at:
                self.write_session(record(self.root, process.pid, generation=publish_generation or generation))
            if exit_at is not None and now >= exit_at:
                return process.returncode
            return None

        def load():
            sample = per_core(now) if callable(per_core) else per_core
            return {'load_1m': None if sample is None else sample * 8, 'cpus': 8, 'per_core': sample}

        def sleep(seconds):
            nonlocal now
            now += seconds
            if partial and finish_partial:
                self.write_session(record(self.root, process.pid, generation=generation))
            if now > 500:
                raise AssertionError('boot did not stop at its capped deadline')

        def spawn(command, **kwargs):
            nonlocal generation
            self.assertTrue(kwargs['start_new_session'])
            generation = kwargs['env']['DEV_LOOP_GENERATION']
            kwargs['stdout'].write(log_text)
            return process

        loop.clock = lambda: now
        loop.sleep = sleep
        process.poll.side_effect = poll
        with redirect_stderr(io.StringIO()) as err, mock.patch.object(loop, 'load', side_effect=load), \
                mock.patch.object(cli, 'Loop', return_value=loop), \
                mock.patch.object(cli, 'runner_command'), \
                mock.patch.object(cli, 'runner_version', return_value={'commit': 'fake'}), \
                mock.patch.object(cli, 'session_owner', return_value={}), \
                mock.patch.object(cli.subprocess, 'Popen', side_effect=spawn), \
                mock.patch.object(cli.shutil, 'which', return_value='/fake/client'), \
                mock.patch.object(loop, 'attest'), \
                mock.patch.object(cli.os, 'killpg', side_effect=signals) as killpg, \
                mock.patch.object(cli.os, 'kill') as kill:
            with redirect_stdout(io.StringIO()) as out:
                code = cli.main(['--root', str(self.root), *args, 'up'])
            receipt = json.loads(out.getvalue())
        self.boot_stderr = err.getvalue()
        kill.assert_not_called()
        return receipt, code, now, killpg

    # INTENT-TEST: LOOP-BOOT-BUDGET-021
    def test_boot_budget_scales_with_load_and_is_capped(self):
        for per_core, seconds in ((0, 90), (0.25, 112.5), (1, 180), (10, 450), (None, 180)):
            with self.subTest(per_core=per_core):
                self.assertEqual(seconds, cli.boot_budget(per_core))

    # INTENT-TEST: LOOP-BOOT-BUDGET-021
    def test_a_loaded_boot_is_not_killed_at_90_seconds(self):
        receipt, code, _, killpg = self.boot_with_load(3.0, publish_at=200, args=('--timeout', '1'))
        self.assertEqual(('ready', 0), (receipt['status'], code))
        killpg.assert_not_called()

    # INTENT-TEST: LOOP-BOOT-BUDGET-021
    # INTENT-TEST: LOOP-BOOT-RECHECK-031
    def test_a_boot_timeout_reports_its_budget_and_load(self):
        log = 'starting\n' * (1 << 17) + 'waiting for JVM\n\n'
        receipt, code, now, killpg = self.boot_with_load(3.0, log_text=log)
        killpg.assert_called_once_with(123, cli.signal.SIGTERM)
        self.assertAlmostEqual(360, now)
        self.assertEqual(('unknown', 2), (receipt['status'], code))
        self.assertEqual(('boot', 'timeout'), (receipt['stage'], receipt['cause']))
        self.assertEqual({'seconds': 360, 'per_core_start': 3.0, 'per_core_end': 3.0,
                          'load_1m_end': 24.0}, receipt['boot_budget'])
        self.assertEqual(len(log.encode()), receipt['boot_log_bytes'])
        self.assertEqual('waiting for JVM', receipt['boot_log_last_line'])
        self.assertEqual(str(self.run_dir / 'boot.log'), receipt['boot_log'])
        self.assertIn(str(self.run_dir / 'boot.log'), self.boot_stderr)
        self.assertEqual('startup exceeded 360 seconds (per-core load 3 at start, 3 at end); see boot.log',
                         receipt['error'])
        self.assertEqual(receipt, json.loads((self.run_dir / 'last-result.json').read_text()))

    # INTENT-TEST: LOOP-BOOT-RECHECK-031
    def test_a_partial_session_at_the_deadline_gets_a_backoff(self):
        receipt, code, now, killpg = self.boot_with_load(0, partial_at=90)
        self.assertEqual(('ready', 0), (receipt['status'], code))
        self.assertGreater(now, 90)
        killpg.assert_not_called()

    # INTENT-TEST: LOOP-BOOT-RECHECK-031
    def test_a_session_still_partial_after_the_deadline_times_out(self):
        receipt, code, now, killpg = self.boot_with_load(0, partial_at=90, finish_partial=False)
        self.assertEqual(('unknown', 'boot', 'timeout', 2),
                         (receipt['status'], receipt.get('stage'), receipt.get('cause'), code))
        self.assertGreater(now, 90)
        self.assertIn('Expecting property name', receipt.get('boot_session_error', ''))
        self.assertIn(receipt['boot_session_error'], self.boot_stderr)
        killpg.assert_called_once_with(123, cli.signal.SIGTERM)

    # INTENT-TEST: LOOP-BOOT-BUDGET-021
    def test_a_session_published_at_the_deadline_is_not_killed(self):
        receipt, code, now, killpg = self.boot_with_load(0, publish_at=90)
        self.assertEqual(('ready', 0), (receipt['status'], code))
        self.assertAlmostEqual(90.1, now)
        killpg.assert_not_called()

    # INTENT-TEST: LOOP-BOOT-BUDGET-021
    def test_a_different_generation_at_the_deadline_is_reported(self):
        receipt, code, _, killpg = self.boot_with_load(0, publish_at=90, publish_generation=GEN)
        self.assertEqual(('unknown', 2), (receipt['status'], code))
        self.assertEqual('unexpected generation during startup', receipt['error'])
        killpg.assert_not_called()
        self.assertEqual(GEN, json.loads((self.run_dir / 'session.json').read_text())['generation'])

    # INTENT-TEST: LOOP-BOOT-BUDGET-021
    def test_an_exit_at_the_deadline_is_a_definite_failure(self):
        receipt, code, now, killpg = self.boot_with_load(0, exit_at=90)
        self.assertEqual(('failed', 1), (receipt['status'], code))
        self.assertEqual(('boot', 'exited', 7), (receipt['stage'], receipt['cause'], receipt['boot_exit']))
        self.assertAlmostEqual(90, now)
        killpg.assert_not_called()

    # INTENT-TEST: LOOP-BOOT-BUDGET-021
    def test_a_boot_timeout_escalates_and_reports_uncertain_cleanup(self):
        expired = subprocess.TimeoutExpired('fake-clojure', 10)
        for second_wait in (-9, expired):
            with self.subTest(second_wait=second_wait):
                receipt, code, _, killpg = self.boot_with_load(0, waits=[expired, second_wait])
                self.assertEqual([mock.call(123, cli.signal.SIGTERM), mock.call(123, cli.signal.SIGKILL)],
                                 killpg.call_args_list)
                self.assertEqual(('unknown', 2, 'timeout'), (receipt['status'], code, receipt['cause']))
                may_be_running = second_wait is expired
                self.assertEqual(may_be_running, receipt.get('boot_group_may_be_running', False))
                self.assertEqual(may_be_running, 'owned process group may still be running' in receipt['error'])

    # INTENT-TEST: LOOP-BOOT-BUDGET-021
    def test_a_boot_timeout_survives_a_disappearing_group(self):
        expired = subprocess.TimeoutExpired('fake-clojure', 10)
        for waits, signals in (
            ([0], [ProcessLookupError]),
            ([expired, 0], [None, ProcessLookupError]),
        ):
            with self.subTest(waits=waits):
                receipt, code, _, killpg = self.boot_with_load(0, waits=waits, signals=signals)
                self.assertEqual(('unknown', 2, 'timeout'), (receipt['status'], code, receipt['cause']))
                self.assertEqual(len(signals), killpg.call_count)

    # INTENT-TEST: LOOP-BOOT-BUDGET-021
    def test_rising_load_extends_boot_and_falling_load_keeps_that_budget(self):
        def per_core(now):
            return 3.0 if 30 <= now < 50 else 0.0

        receipt, code, now, killpg = self.boot_with_load(per_core)
        self.assertEqual(('unknown', 2), (receipt['status'], code))
        self.assertAlmostEqual(360, now)
        self.assertEqual({'seconds': 360, 'per_core_start': 0.0, 'per_core_end': 0.0,
                          'load_1m_end': 0.0}, receipt['boot_budget'])
        killpg.assert_called_once_with(123, cli.signal.SIGTERM)

    # INTENT-TEST: LOOP-BOOT-BUDGET-021
    def test_unavailable_load_at_spawn_or_during_boot_gives_a_busy_budget(self):
        for load, start, end, load_end in (
            (lambda now: None if now == 0 else 0.0, None, 0.0, 0.0),
            (lambda now: None if now >= 30 else 0.0, 0.0, None, None),
        ):
            with self.subTest(per_core_start=start):
                receipt, code, now, killpg = self.boot_with_load(load)
                self.assertEqual(('unknown', 2, 'timeout'), (receipt['status'], code, receipt['cause']))
                self.assertAlmostEqual(180, now)
                self.assertEqual({'seconds': 180, 'per_core_start': start, 'per_core_end': end,
                                  'load_1m_end': load_end}, receipt['boot_budget'])
                killpg.assert_called_once_with(123, cli.signal.SIGTERM)

    # INTENT-TEST: LOOP-BOOT-BUDGET-021
    # INTENT-TEST: LOOP-LOCK-TIMEOUT-028
    def test_the_lock_wait_outlasts_a_long_boot(self):
        now = 0
        release_at = 479

        def flock(lock, operation):
            if operation != cli.fcntl.LOCK_UN and now < release_at:
                raise BlockingIOError

        def sleep(seconds):
            nonlocal now
            now += 1
            if now > 600:
                raise AssertionError('the lock wait never timed out')

        with mock.patch.object(cli.fcntl, 'flock', side_effect=flock), \
                mock.patch.object(cli.time, 'monotonic', side_effect=lambda: now), \
                mock.patch.object(cli.time, 'sleep', side_effect=sleep), \
                mock.patch.object(cli.Loop, 'command', return_value={'status': 'stopped'}):
            receipt, code = self.invoke('down')
            self.assertEqual(('stopped', 0, 479), (receipt['status'], code, receipt['queue_s']))

    # INTENT-TEST: LOOP-MAC-LOCK-037
    def test_native_exclusive_runner_lock_is_obtainable(self):
        lock_path = self.run_dir / 'lock'
        lock_path.touch()
        with lock_path.open('r+') as lock:
            cli.lock_runner_exclusive(lock)

    # INTENT-TEST: LOOP-MAC-LOCK-037
    def test_native_exclusive_runner_lock_excludes_both_lock_kinds(self):
        lock_path = self.run_dir / 'lock'
        lock_path.touch()
        for kind in ('flock', 'lockf'):
            with self.subTest(holder=kind):
                holder = subprocess.Popen(
                    [sys.executable, '-c',
                     'import fcntl, sys, time\n'
                     f'f = open({str(lock_path)!r}, "r+")\n'
                     f'fcntl.{kind}(f, fcntl.LOCK_EX)\n'
                     'print("held", flush=True)\n'
                     'sys.stdin.read()\n'],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                try:
                    self.assertEqual('held', holder.stdout.readline().strip())
                    with lock_path.open('r+') as lock, self.assertRaises(BlockingIOError):
                        cli.lock_runner_exclusive(lock)
                finally:
                    holder.stdin.close()
                    holder.wait(10)
                    holder.stdout.close()

    # INTENT-TEST: LOOP-MAC-LOCK-037
    def test_macos_exclusive_runner_lock_takes_flock_alone(self):
        calls = []
        with mock.patch.object(cli.sys, 'platform', 'darwin'), \
                mock.patch.object(cli.fcntl, 'flock', lambda f, op: calls.append(('flock', op))), \
                mock.patch.object(cli.fcntl, 'lockf', lambda f, op: calls.append(('lockf', op))):
            cli.lock_runner_exclusive(object())
        self.assertEqual([('flock', cli.fcntl.LOCK_EX | cli.fcntl.LOCK_NB)], calls)
        calls.clear()
        with mock.patch.object(cli.sys, 'platform', 'linux'), \
                mock.patch.object(cli.fcntl, 'flock', lambda f, op: calls.append(('flock', op))), \
                mock.patch.object(cli.fcntl, 'lockf', lambda f, op: calls.append(('lockf', op))):
            cli.lock_runner_exclusive(object())
        self.assertEqual(['flock', 'lockf'], [name for name, _ in calls])

    # INTENT-TEST: LOOP-LOCK-TIMEOUT-028
    def test_a_lock_timeout_emits_an_unknown_receipt(self):
        latest = self.run_dir / 'last-result.json'
        latest.write_text('owner receipt')
        for busy_lock in ('flock', 'lockf'):
            with self.subTest(busy_lock=busy_lock):
                now = 0.0

                def busy(lock, operation):
                    if operation != cli.fcntl.LOCK_UN:
                        raise BlockingIOError

                def sleep(seconds):
                    nonlocal now
                    self.assertLess(now, 500)
                    now += 1

                with mock.patch.object(cli.sys, 'platform', 'linux'), \
                        mock.patch.object(cli.fcntl, busy_lock, side_effect=busy), \
                        mock.patch.object(cli.time, 'monotonic', side_effect=lambda: now), \
                        mock.patch.object(cli.time, 'sleep', side_effect=sleep), \
                        mock.patch.object(cli.Loop, 'command') as command:
                    receipt, code = self.invoke('down')
                command.assert_not_called()
                self.assertEqual(('dev-loop.v1', 'unknown', 'lock', 2),
                                 (receipt['schema'], receipt['status'], receipt['stage'], code))
                self.assertEqual(round(now, 4), receipt['queue_s'])
                self.assertEqual(480, receipt['queue_s'])
                self.assertIn('runner busy for 480 seconds', receipt['error'])
                self.assertEqual(receipt, json.loads(Path(receipt['wrapper_receipt']).read_text()))
                self.assertEqual('owner receipt', latest.read_text())


@unittest.skipUnless(shutil.which('git'), 'git is required')
class DirtyCodeTest(unittest.TestCase):
    # INTENT-TEST: LOOP-DIRTY-CODE-020
    def test_dirty_code_counts_only_what_the_runner_executes(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp).resolve()
            for rel in ('deps.edn', 'src/a.clj', 'bin/x', '.beads/interactions.jsonl', 'docs/d.md'):
                (checkout / rel).parent.mkdir(parents=True, exist_ok=True)
                (checkout / rel).write_text('0')
            subprocess.run(['git', 'init', '-q', str(checkout)], check=True)
            subprocess.run(['git', '-C', str(checkout), 'add', '.'], check=True)
            subprocess.run(['git', '-C', str(checkout), '-c', 'user.name=Test', '-c',
                            'user.email=test@example.com', 'commit', '-qm', 'fixture'], check=True)

            def facts():
                with mock.patch.object(cli, 'LIBRARY', checkout), mock.patch.object(cli, 'RUNNER_GIT_CACHE', {}):
                    v = cli.runner_version()
                return v['dirty'], v['dirty_code']

            self.assertEqual((False, False), facts(), 'everything committed')
            (checkout / '.beads/interactions.jsonl').write_text('1')
            (checkout / 'docs/d.md').write_text('1')
            self.assertEqual((True, False), facts(), 'only bookkeeping and docs changed')
            (checkout / 'src/a.clj').write_text('1')
            self.assertEqual((True, True), facts(), 'a tracked source file changed')
            subprocess.run(['git', '-C', str(checkout), 'checkout', '-q', '--', 'src/a.clj'], check=True)
            (checkout / 'bin/new-tool').write_text('1')
            self.assertEqual((True, True), facts(), 'an untracked file under bin')
        with mock.patch.object(cli, 'runner_git_facts', return_value={'commit': None, 'status': None}):
            self.assertIsNone(cli.runner_version()['dirty_code'], 'not a git checkout')


    def clean_git_checkout(self, tmp):
        checkout = Path(tmp).resolve()
        (checkout / 'docs').mkdir()
        (checkout / 'src').mkdir()
        (checkout / 'docs/a.md').write_text('docs')
        (checkout / 'src/a.clj').write_text('code')
        self.git(checkout, 'init', '-q')
        self.git(checkout, 'add', '.')
        self.git(checkout, '-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-qm', 'fixture')
        return checkout

    def git(self, checkout, *args):
        subprocess.run(['git', '-C', str(checkout), *args], check=True)

    def dirty_code(self, checkout):
        with mock.patch.object(cli, 'LIBRARY', checkout), mock.patch.object(cli, 'RUNNER_GIT_CACHE', {}):
            return cli.runner_version()['dirty_code']

    # INTENT-TEST: LOOP-DIRTY-PATHS-027
    def test_dirty_code_handles_git_rename_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout = self.clean_git_checkout(tmp)
            self.git(checkout, 'mv', 'docs/a.md', 'docs/b.md')
            self.assertFalse(self.dirty_code(checkout))
            self.git(checkout, 'mv', 'src/a.clj', 'docs/b.clj')
            self.assertTrue(self.dirty_code(checkout), 'the source of a rename counts')

    # INTENT-TEST: LOOP-DIRTY-PATHS-027
    def test_dirty_code_preserves_literal_git_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout = self.clean_git_checkout(tmp)
            (checkout / 'docs/notes -> src').mkdir()
            (checkout / 'docs/notes -> src/only-docs.md').write_text('docs')
            newline_path = checkout / 'docs/notes\n?? src'
            newline_path.mkdir()
            (newline_path / 'only-docs.md').write_text('docs')
            self.assertFalse(self.dirty_code(checkout))
            (checkout / 'src/café .clj').write_text('code')
            self.assertTrue(self.dirty_code(checkout), 'Git would quote the source path')

    # INTENT-TEST: LOOP-DIRTY-PATHS-027
    def test_dirty_code_preserves_undecodable_git_bytes(self):
        # Inject Git's bytes so this also runs on filesystems that require valid UTF-8.
        status = b' M src/raw-\xff.clj\0'
        results = [subprocess.CompletedProcess([], 0, b'abc1234\n'),
                   subprocess.CompletedProcess([], 0, status)]
        with mock.patch.object(cli, 'RUNNER_GIT_CACHE', {}), \
                mock.patch.object(cli.subprocess, 'run', side_effect=results):
            self.assertEqual(status, os.fsencode(cli.runner_git_facts()['status']))
            self.assertTrue(cli.runner_version()['dirty_code'])

    # INTENT-TEST: LOOP-DIRTY-PATHS-027
    def test_dirty_code_checks_copies_without_losing_status_bytes(self):
        self.assertTrue(cli.code_dirty(' C docs/copy.clj\0src/a.clj\0'))
        self.assertFalse(cli.code_dirty('C  docs/copy.clj\0docs/a.clj\0'))

    # INTENT-TEST: LOOP-DIRTY-PATHS-027
    def test_truncated_git_status_cannot_prove_clean_code(self):
        for output in ('R  docs/renamed.md', 'R  docs/renamed.md\0', ' M docs/old.md\n'):
            with self.subTest(output=output):
                facts = {'commit': 'abc1234', 'status': output}
                with mock.patch.object(cli, 'runner_git_facts', return_value=facts):
                    version = cli.runner_version()
                self.assertTrue(version['dirty'])
                self.assertIsNone(version['dirty_code'])


class OutsideScopeRenderTest(unittest.TestCase):
    # INTENT-TEST: AGENT-OUTSIDE-SCOPE-LOAD-023
    # INTENT-TEST: LOOP-CLI-DIAGNOSTICS-026
    def test_outside_scope_load_errors_are_rendered(self):
        receipt = {'status': 'pass', 'outside-scope-load-errors': [
            {'namespace': 'openai.openai-talks-test', 'file': 'test/openai/openai_talks_test.clj', 'line': 1,
             'message': "namespace 'openai.openai-talks' not found"}]}
        text = cli.render_check(receipt)
        self.assertIn('openai.openai-talks-test', text)
        self.assertIn('test/openai/openai_talks_test.clj:1', text)
        self.assertIn('not requested', text)
        self.assertIn('cold suite will fail', text)
        self.assertEqual('', cli.render_outside_scope({'status': 'pass'}))
        unreadable = cli.render_outside_scope({'outside-scope-load-errors': [
            {'file': 'test/eof_test.clj', 'message': 'EOF while reading'}]})
        self.assertIn('unreadable ns form (test/eof_test.clj)', unreadable)
        self.assertNotIn('None', unreadable)


    # INTENT-TEST: LOOP-CLI-DIAGNOSTICS-026
    def test_outside_scope_load_errors_without_a_message_use_a_fallback(self):
        for error in ({}, {'message': None}):
            text = cli.render_outside_scope({'outside-scope-load-errors': [error]})
            self.assertIn('load error', text)
            self.assertNotIn('None', text)

    # INTENT-TEST: LOOP-CLI-DIAGNOSTICS-026
    def test_the_not_loaded_count_is_rendered_once(self):
        # Receipt projection captured by the cold gate in defects_test.clj's
        # a-broken-test-namespace-outside-the-request-does-not-block-the-probe.
        receipt = json.loads('{"not-loaded-namespaces":3,"closure":{"selected":1,"total":4}}')
        self.assertEqual(1, cli.render_check(receipt).splitlines().count(
            'test-focus: not loaded: 3 namespaces outside the request'))
        self.assertEqual('', cli.render_outside_scope({'not-loaded-namespaces': 0}))


# ---------------------------------------------------------------- ks-1ag: probes under load

from unittest import mock

IDLE = {'load_1m': 0.8, 'cpus': 8, 'per_core': 0.1}
LOADED = {'load_1m': 70.0, 'cpus': 8, 'per_core': 8.75}


class ProbeBudgetTest(unittest.TestCase):
    # INTENT-TEST: LOOP-PROBE-UNVERIFIED-003
    def test_budget_scales_with_load_per_core_and_is_bounded(self):
        idle = cli.probe_budget(0.1)
        self.assertEqual(2, idle['attempts'])
        self.assertLessEqual(idle['timeout_s'], 6)
        loaded = cli.probe_budget(8.75)
        self.assertEqual(3, loaded['attempts'])
        self.assertGreater(loaded['timeout_s'], 8, 'the measured false negative was an 8 s wait at load 70')
        for per_core in (0, 0.5, 1, 3, 8.75, 15, 500, None):
            b = cli.probe_budget(per_core)
            worst = b['attempts'] * (b['timeout_s'] + b['client_margin_s']) + sum(b['backoff_s'])
            self.assertLess(worst, 120, 'a probe must finish inside the 120 s lock wait')
            self.assertLessEqual(b['timeout_s'], cli.PROBE_MAX_S)
            self.assertEqual(b['attempts'] - 1, len(b['backoff_s']))

    # INTENT-TEST: LOOP-PROBE-UNVERIFIED-003
    def test_unknown_load_is_treated_as_busy(self):
        self.assertEqual(cli.probe_budget(1.0), cli.probe_budget(None))
        self.assertEqual(None, cli.load_per_core(getloadavg=lambda: (_ for _ in ()).throw(OSError()),
                                                 cpus=lambda: 8)['per_core'])
        self.assertEqual(8.75, cli.load_per_core(getloadavg=lambda: (70.0, 1, 1), cpus=lambda: 8)['per_core'])


class AttestUnderLoadTest(Workspace):
    """attest() with a stubbed transport: timeouts are retried, then reported unverified."""

    def loop(self, answers, load=LOADED):
        loop = cli.Loop(self.root, ':test', {}, False)
        loop.load = lambda: load
        self.sleeps, self.calls = [], []
        loop.sleep = lambda s: self.sleeps.append(s) or self.on_sleep()
        self.on_sleep = lambda: None
        answers = list(answers)

        def evaluate(session, expression, timeout=120, margin=3, budget=None):
            self.calls.append(timeout)
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        loop.evaluate = evaluate
        return loop

    def session(self):
        return record(self.root, 4242)

    def timeout(self, n=0):
        rid = 'req-' + str(n)
        return cli.NoReceipt('nREPL returned no terminal receipt: clj-nrepl-eval timed out after 8s',
                             self.run_dir / ('transport-' + rid + '.json'), rid)

    # INTENT-TEST: LOOP-PROBE-UNVERIFIED-003
    def test_every_probe_timing_out_is_unverified_with_evidence(self):
        loop = self.loop([self.timeout(n) for n in range(3)])
        with self.assertRaises(cli.Unverified) as caught:
            loop.attest(self.session())
        evidence = caught.exception.evidence
        self.assertEqual([20, 20, 20], self.calls, 'the wait scales with load per core')
        self.assertEqual([1, 2], self.sleeps, 'retries back off')
        self.assertEqual(3, len(evidence['attempts']))
        self.assertEqual((4242, 45678, GEN), (evidence['pid'], evidence['port'], evidence['generation']))
        self.assertEqual(8.75, evidence['per_core'])
        self.assertIn('timed out', evidence['attempts'][0]['detail'])
        self.assertIn('not starting another JVM', str(caught.exception))

    # INTENT-TEST: LOOP-PROBE-UNVERIFIED-003
    def test_a_retry_that_answers_attests(self):
        loop = self.loop([self.timeout(), dict(self.session())])
        self.assertEqual(4242, loop.attest(self.session())['pid'])
        self.assertEqual(2, len(self.calls))

    # INTENT-TEST: LOOP-PROBE-UNVERIFIED-003
    def test_a_late_answer_to_an_earlier_probe_counts(self):
        first = self.timeout()
        loop = self.loop([first])
        late = {'request-id': first.request_id, 'value': self.session()}
        self.on_sleep = lambda: first.response_path.write_text(json.dumps(late))
        self.assertEqual(GEN, loop.attest(self.session())['generation'])
        self.assertEqual(1, len(self.calls), 'no second probe once the first one answered late')

    # INTENT-TEST: LOOP-PROBE-UNVERIFIED-003
    def test_an_identity_mismatch_is_not_retried(self):
        loop = self.loop([dict(self.session(), generation='other')])
        with self.assertRaisesRegex(RuntimeError, 'identity mismatch'):
            loop.attest(self.session())
        self.assertEqual(1, len(self.calls))


class UnverifiedSessionTest(Workspace):
    """Through main(): a live, owned, unanswering runner is never replaced or called ready."""

    def setUp(self):
        super().setUp()
        self.write_session(dict(record(self.root, 4242), aliases=':test'))
        self.real_popen = cli.subprocess.Popen
        self.patches = [
            mock.patch.object(cli, 'classify', lambda session, root: {'state': 'live', 'reason': 'owned-and-listening', 'owned': True}),
            mock.patch.object(cli, 'load_per_core', lambda: LOADED),
            mock.patch.object(cli.Loop, 'evaluate', self.no_answer),
            mock.patch.object(cli.subprocess, 'Popen', self.no_new_jvm),
            mock.patch.object(cli.time, 'sleep', lambda s: None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        super().tearDown()

    def no_answer(self, session, expression, timeout=120, margin=3):
        raise cli.NoReceipt('nREPL returned no terminal receipt: clj-nrepl-eval timed out after 8s')

    def no_new_jvm(self, *args, **kwargs):
        if args[0][0] == 'git':
            return self.real_popen(*args, **kwargs)
        raise AssertionError('a second JVM must never start for an unverified root')

    # INTENT-TEST: LOOP-PROBE-UNVERIFIED-003
    def test_status_and_up_report_unverified_and_keep_the_record(self):
        for command in ('status', 'up', 'check'):
            args = (command, 'a.core-test') if command == 'check' else (command,)
            receipt, code = self.invoke(*args)
            self.assertEqual('unverified', receipt['status'], (command, receipt.get('error')))
            self.assertEqual(2, code)
            self.assertEqual(4242, receipt['pid'])
            self.assertEqual(3, len(receipt['evidence']['attempts']))
            self.assertNotIn('no owned test process', receipt['error'])
        self.assertTrue((self.run_dir / 'session.json').exists(), 'the record is kept')
        self.assertEqual([], self.archives())
        self.assertFalse((self.run_dir / 'tainted').exists())

    # INTENT-TEST: LOOP-PROBE-UNVERIFIED-003
    def test_down_stops_an_owned_runner_that_does_not_answer(self):
        stopped = []
        with mock.patch.object(cli.Loop, 'terminate', lambda loop, pid: stopped.append(pid)):
            receipt, code = self.invoke('down')
        self.assertEqual(('stopped', 0, [4242]), (receipt['status'], code, stopped))


def fake_focus(tmp, status_json, up_json='{"status": "ready"}', up_exit=0):
    """A copy of test-focus beside a fake sublime-loop that logs its commands."""
    bin_dir = Path(tmp) / 'bin'
    bin_dir.mkdir()
    (bin_dir / 'test-focus').write_text((SCRIPT.parent / 'test-focus').read_text())
    log = Path(tmp) / 'calls.log'
    fake = bin_dir / 'sublime-loop'
    fake.write_text('#!/usr/bin/env bash\n'
                    'echo "$*" >> ' + str(log) + '\n'
                    'case " $* " in\n'
                    "  *' status '*) echo '" + status_json + "' ;;\n"
                    "  *' up '*) echo '" + up_json + "'; exit " + str(up_exit) + " ;;\n"
                    "  *' check '*) echo '{\"status\": \"pass\"}' ;;\n"
                    'esac\n')
    for f in (fake, bin_dir / 'test-focus'):
        f.chmod(0o755)
    return str(bin_dir / 'test-focus'), log


class TestFocusStatusRoutingTest(unittest.TestCase):
    def run_focus(self, status_json):
        with tempfile.TemporaryDirectory() as tmp:
            focus, log = fake_focus(tmp, status_json)
            done = subprocess.run([focus, '--root', '.', 'a.core-test'], capture_output=True, text=True, timeout=30)
            return done, log.read_text().split()

    # INTENT-TEST: LOOP-RECYCLE-METASPACE-048
    def test_focus_names_metaspace_retirement(self):
        previous = {'reason': 'recycle-metaspace', 'metaspace_mib': 312, 'check_count': 140}
        with tempfile.TemporaryDirectory() as tmp:
            focus, log = fake_focus(tmp, json.dumps({'status': 'stopped', 'previous_exit': previous}))
            done = subprocess.run([focus, '--root', '.', '--recycle-metaspace-mib', '42', 'a.core-test'],
                                  capture_output=True, text=True, timeout=30)
            self.assertIn('--recycle-metaspace-mib 42 up', log.read_text())
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertIn('COLD START: previous warm JVM recycled at 312 MiB metaspace after 140 checks', done.stderr)
        self.assertEqual('pass', json.loads(done.stdout)['status'])

    # INTENT-TEST: LOOP-IDLE-RESET-033
    def test_focus_names_idle_retirement(self):
        done, calls = self.run_focus(json.dumps({
            'status': 'stopped', 'previous_exit': {'reason': 'idle-ttl', 'idle_minutes': 15,
            'idle_s': 920, 'at': '2026-11-29T06:16:00Z'},
        }))
        from datetime import datetime, timedelta
        last_check = (datetime.fromisoformat('2026-11-29T06:16:00+00:00')
                      - timedelta(seconds=920)).astimezone().strftime('%H:%M')
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertIn(f'COLD START: the warm JVM stopped after 15 idle minutes (last check {last_check}). '
                      'Booting a new one.', done.stderr)
        self.assertNotIn('no warm JVM for this root', done.stderr)
        self.assertIn('up', calls)

    # INTENT-TEST: LOOP-RUN-LIMIT-034
    def test_focus_names_run_limit_retirement(self):
        done, calls = self.run_focus(json.dumps({
            'status': 'stopped', 'previous_exit': {'reason': 'run-limit', 'max_check_minutes': 15,
                                                  'running': ['a.core-test']},
        }))
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertIn('COLD START: the warm JVM stopped a check that exceeded 15 minutes '
                      '(running: a.core-test). Booting a new one.', done.stderr)
        self.assertIn('up', calls)

    # INTENT-TEST: LOOP-RUN-LIMIT-034
    def test_run_limit_between_status_and_check_names_the_timeout(self):
        reason = 'check exceeded 15 minutes: stopped; runner restarted (running: a.core-test)'
        receipt = json.dumps({'status': 'unknown',
                              'error': 'no owned test process; run sublime-loop up',
                              'previous_exit': {'reason': 'run-limit', 'error': reason}})
        with tempfile.TemporaryDirectory() as tmp:
            focus, log = fake_focus(tmp, '{"status": "ready"}')
            loop = Path(focus).with_name('sublime-loop')
            loop.write_text(loop.read_text().replace("  *' check '*)", "  *' check '*) "
                f"if ! grep -q ' up$' {log}; then echo '{receipt}'; exit 2; fi; "))
            done = subprocess.run([focus, '--root', '.', 'a.core-test'], capture_output=True, text=True, timeout=30)
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertIn('COLD START: ' + reason, done.stderr)
        self.assertEqual('pass', json.loads(done.stdout)['status'])

    # INTENT-TEST: LOOP-BOOT-FAILED-019
    def test_a_failed_boot_prints_its_cause_on_stderr(self):
        up = ('{"status": "failed", "stage": "boot", "cause": "classpath", '
              '"error_detail": "Error building classpath. Local lib genek/logging not found: /x"}')
        with tempfile.TemporaryDirectory() as tmp:
            focus, log = fake_focus(tmp, '{"status": "stopped"}', up_json=up, up_exit=1)
            done = subprocess.run([focus, '--root', '.', 'a.core-test'], capture_output=True, text=True, timeout=30)
            calls = log.read_text().split()
        self.assertEqual(1, done.returncode)
        self.assertEqual(up + '\n', done.stdout, 'the failed boot receipt is the one receipt')
        self.assertIn('test-focus: the warm JVM did not start (classpath): '
                      'Error building classpath. Local lib genek/logging not found: /x', done.stderr)
        self.assertNotIn('check', calls)

    # INTENT-TEST: LOOP-CLI-DIAGNOSTICS-026
    def test_a_failed_boot_without_a_cause_prints_unknown(self):
        up = '{"status": "failed", "error_detail": "launch failed"}'
        with tempfile.TemporaryDirectory() as tmp:
            focus, _ = fake_focus(tmp, '{"status": "stopped"}', up_json=up, up_exit=1)
            done = subprocess.run([focus, '--root', '.', 'a.core-test'], capture_output=True, text=True, timeout=30)
        self.assertEqual(1, done.returncode)
        self.assertEqual(up + '\n', done.stdout)
        self.assertIn('test-focus: the warm JVM did not start (unknown): launch failed', done.stderr)

    # INTENT-TEST: LOOP-PROBE-UNVERIFIED-003
    def test_unverified_is_reported_and_never_cold_started(self):
        done, calls = self.run_focus('{"status": "unverified", "pid": 7503}')
        self.assertEqual(2, done.returncode)
        self.assertIn('UNVERIFIED', done.stderr)
        self.assertNotIn('COLD START', done.stderr)
        self.assertEqual('{"status": "unverified", "pid": 7503}\n', done.stdout)
        self.assertNotIn('up', calls)
        self.assertNotIn('check', calls)

    # INTENT-TEST: LOOP-PROBE-UNVERIFIED-003
    def test_a_loop_error_is_reported_and_never_cold_started(self):
        done, calls = self.run_focus('{"status": "unknown", "error": "runner busy for 120 seconds"}')
        self.assertEqual(2, done.returncode)
        self.assertNotIn('COLD START', done.stderr)
        self.assertNotIn('up', calls)

    # INTENT-TEST: LOOP-PROBE-UNVERIFIED-003
    def test_no_session_is_still_a_cold_start(self):
        done, calls = self.run_focus('{"status": "unknown", "error": "no owned test process; run sublime-loop up"}')
        self.assertEqual(0, done.returncode)
        self.assertIn('COLD START -- no warm JVM for this root', done.stderr)
        self.assertIn('up', calls)
        self.assertEqual('{"status": "pass"}\n', done.stdout)


    # INTENT-TEST: LOOP-RUNNER-LIFETIME-023
    # INTENT-TEST: LOOP-IDLE-RESET-033
    def test_runner_exits_between_status_and_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            focus, log = fake_focus(tmp, '{"status": "ready"}')
            loop = Path(focus).with_name('sublime-loop')
            script = loop.read_text()
            refusal = '{"status": "unknown", "error": "no owned test process; run sublime-loop up"}'
            loop.write_text(script.replace("  *' check '*)", "  *' check '*) "
                f"if ! grep -q ' up$' {log}; then echo '{refusal}'; exit 2; fi; "))
            done = subprocess.run([focus, '--root', '.', 'a.core-test'], capture_output=True, text=True, timeout=30)
            calls = log.read_text().splitlines()
        self.assertEqual(0, done.returncode)
        self.assertIn('COLD START', done.stderr)
        self.assertEqual('{"status": "pass"}\n', done.stdout)
        self.assertEqual(['status', 'check a.core-test', 'up', 'check a.core-test'],
                         [call.removeprefix('--root . ') for call in calls])


# ---------------------------------------------------------------- ks-y5y: parsed deps fingerprint

DEPS = '''{:paths ["src"]
 :deps {org.clojure/clojure {:mvn/version "1.12.0"}}
 :aliases {:test {:extra-paths ["test"]
                  :extra-deps {lambdaisland/kaocha {:mvn/version "1.91.1392"}}
                  :jvm-opts ["-Xmx512m"]}
           :build {:deps {io.github.clojure/tools.build {:mvn/version "0.10.5"}}}}}
'''


class EnvironmentFingerprintTest(Workspace):
    def env(self, text, aliases=':test'):
        (self.root / 'deps.edn').write_text(text)
        return cli.environment_fingerprint(self.root, aliases)

    # INTENT-TEST: LOOP-ENV-FINGERPRINT-004
    def test_comments_whitespace_and_key_order_do_not_restart(self):
        base = self.env(DEPS)
        commented = DEPS.replace(':jvm-opts', ';; @spec LOOP-1 the heap cap (a ; in a comment)\n :jvm-opts')
        self.assertEqual(base, self.env(commented))
        self.assertEqual(base, self.env(' \n'.join(DEPS.split('\n')) + '\n\n;; trailing\n'))
        self.assertEqual(base, self.env(DEPS.replace('{:paths ["src"]\n :deps', '{:deps').replace(
            ':aliases', ':paths ["src"],\n :aliases')))
        self.assertEqual(base, self.env(DEPS.replace(':jvm-opts', '#_ :old-key #_ [1 2]\n :jvm-opts')))

    # INTENT-TEST: LOOP-ENV-FINGERPRINT-004
    def test_an_unused_alias_does_not_restart(self):
        base = self.env(DEPS)
        self.assertEqual(base, self.env(DEPS.replace('0.10.5', '0.10.6')))

    # INTENT-TEST: LOOP-ENV-FINGERPRINT-004
    def test_what_the_runner_classpath_and_jvm_use_does_restart(self):
        base = self.env(DEPS)
        for old, new in (('"1.12.0"', '"1.12.1"'),          # :deps
                         ('["src"]', '["src" "dev"]'),      # :paths
                         ('["test"]', '["test" "fx"]'),     # used alias :extra-paths
                         ('1.91.1392', '1.91.1393'),        # used alias :extra-deps
                         ('-Xmx512m', '-Xmx1g')):           # used alias :jvm-opts
            self.assertNotEqual(base, self.env(DEPS.replace(old, new)), new)
        self.assertNotEqual(base, self.env(DEPS, ':test:build'), 'another alias set restarts')
        self.assertNotEqual(base, self.env(DEPS.replace(':aliases {', ':mvn/repos {"x" {:url "u"}}\n :aliases {')))

    # INTENT-TEST: LOOP-ENV-FINGERPRINT-004
    def test_unreadable_deps_fall_back_to_bytes(self):
        broken = DEPS + '}'
        base = self.env(broken)
        self.assertNotEqual(base, self.env(broken + ';; comment'), 'unparsed: any edit restarts')

    # INTENT-TEST: LOOP-ENV-FINGERPRINT-004
    def test_the_reader_handles_config_edn_forms(self):
        text = ('{:a #{3 1 2} :b \\c :c "x;y\\"z" :d #kaocha/v1 {:k ^:meta [1]} :e #"re" '
                ':f ##Inf :g #:ns{:x 1} :h (1 2)}')
        self.assertEqual('{:a #{1 2 3} :b \\c :c "x;y\\"z" :d #kaocha/v1 {:k [1]} :e #"re" :f ##Inf '
                         ':g #:ns {:x 1} :h (1 2)}', cli.canonical(cli.read_edn(text)))
        for bad in ('{:a}', '{:a 1', '[1] [2]', '"open', ')'):
            with self.assertRaises(cli.EdnError, msg=bad):
                cli.read_edn(bad)

    # INTENT-TEST: LOOP-ENV-FINGERPRINT-004
    def test_a_comment_only_deps_edit_does_not_ask_for_a_restart(self):
        (self.root / 'deps.edn').write_text(DEPS)
        loop = cli.Loop(self.root, ':test', {}, False)
        session = dict(record(self.root, os.getpid()), aliases=':test',
                       environment=cli.environment_fingerprint(self.root, ':test'))
        loop.load_session = lambda attest=True: (session, None)
        loop.evaluate = lambda session, expression, budget=None: {'status': 'pass', 'counts': {'tests': 1}}
        (self.root / 'deps.edn').write_text(';; @spec tags added\n' + DEPS)
        self.assertEqual('pass', loop.command('check', ['a.core-test'])['status'])
        (self.root / 'deps.edn').write_text(DEPS.replace('-Xmx512m', '-Xmx1g'))
        with self.assertRaisesRegex(RuntimeError, 'runner or dependencies changed'):
            loop.command('check', ['a.core-test'])


# ---------------------------------------------------------------- ks-9p5: reload failures

class ReloadFailureTest(CheckTargetTest):
    FAILURE = {'status': 'fail', 'stage': 'reload',
               'error': 'reload of a.core failed at src/a/core.clj:4: EOF while reading',
               'reload-failure': {'namespace': 'a.core', 'at': 'src/a/core.clj:4', 'file': 'src/a/core.clj',
                                  'line': 4, 'phase': 'read-source', 'message': 'EOF while reading'},
               'failures': [{'kind': 'load', 'test': 'a.core', 'at': 'src/a/core.clj:4',
                             'message': 'EOF while reading'}],
               'failures-omitted': 0, 'not-reloaded': ['a.core', 'a.core-test']}

    # INTENT-TEST: LOOP-RELOAD-FAILURE-005
    def test_a_reload_failure_in_a_usable_jvm_is_reported_and_keeps_it_warm(self):
        receipt = self.loop(dict(self.FAILURE, **{'jvm-usable': True})).command('check', ['a.core-test'])
        self.assertEqual('fail', receipt['status'])
        self.assertEqual('a.core', receipt['reload-failure']['namespace'])
        self.assertFalse(self.run_dir.joinpath('tainted').exists(), 'a syntax error must not cost a cold start')
        text = cli.render_failures(receipt)
        self.assertIn('LOAD a.core  src/a/core.clj:4', text)
        self.assertIn('message:  EOF while reading', text)

    # INTENT-TEST: LOOP-RELOAD-FAILURE-005
    def test_an_unhealthy_jvm_still_taints(self):
        self.loop(dict(self.FAILURE, **{'jvm-usable': False})).command('check', ['a.core-test'])
        self.assertTrue(self.run_dir.joinpath('tainted').exists())

    # INTENT-TEST: LOOP-RELOAD-FAILURE-005
    def test_a_reload_failure_is_never_a_pass(self):
        receipt = self.loop(dict(self.FAILURE, status='pass', counts={'tests': 1}, **{'jvm-usable': True})).command(
            'check', ['a.core-test'])
        self.assertEqual('fail', receipt['status'])

    # INTENT-TEST: LOOP-RELOAD-FAILURE-005
    def test_a_failed_dependency_scan_keeps_the_jvm_warm(self):
        self.loop({'status': 'fail', 'stage': 'dependency-scan', 'error': 'bad ns form',
                   'jvm-usable': True}).command('check', ['a.core-test'])
        self.assertFalse(self.run_dir.joinpath('tainted').exists())


class StaleImageTest(CheckTargetTest):
    STALE = {'status': 'fail', 'stage': 'stale-image', 'jvm-usable': True,
             'error': 'stale image: 1 mapping(s) in the warm JVM do not match the files',
             'stale': {'refers': [{'ns': 'a.core', 'sym': 'render', 'class': 'refused', 'lib': 'a.render',
                                   'home': 'render', 'expected': "#'a.render/render",
                                   'defined-at': 'src/a/core.clj:214'}],
                       'defs': [{'ns': 'a.core', 'var': 'render', 'at': 'src/a/core.clj:214', 'unmapped': True}],
                       'check-ms': 2.1},
             'failures': [{'kind': 'stale', 'test': 'a.core/render', 'at': 'src/a/core.clj:1',
                           'message': "a.core's ns form refers render from a.render, but ..."}],
             'failures-omitted': 0}

    # INTENT-TEST: LOOP-STALE-REFER-011
    def test_a_stale_image_fail_is_terminal_and_keeps_the_jvm_warm(self):
        loop = self.loop(self.STALE)
        receipt = loop.command('check', ['a.core-test'])
        self.assertEqual('fail', receipt['status'])
        self.assertEqual('stale-image', receipt['stage'])
        self.assertFalse(loop.taint.exists(), 'a stale image the runner can name must not cost a cold start')
        older = self.loop(dict(self.STALE, **{'jvm-usable': None}))
        older.command('check', ['a.core-test'])
        self.assertTrue(older.taint.exists(), 'without the runner saying the JVM is usable: tainted')

    # INTENT-TEST: LOOP-STALE-REFER-011
    def test_stale_entries_render_like_failures(self):
        text = cli.render_check(dict(self.STALE, load_1m=1.0, cpus=8, per_core=0.13))
        self.assertIn('STALE a.core/render  src/a/core.clj:1', text)
        self.assertIn("message:  a.core's ns form refers render from a.render", text)
        self.assertIn('test-focus: unmapped 1 definition(s) the files no longer have: a.core/render', text)
        clean = cli.render_stale({'status': 'pass', 'stale': {'check-ms': 1.2}})
        self.assertEqual('', clean, 'a clean image adds no line')

    # INTENT-TEST: LOOP-STALE-REPAIR-012
    def test_repair_stale_reaches_the_runner_only_when_asked(self):
        loop = self.loop({'status': 'pass', 'counts': {'tests': 1}})
        loop.command('check', ['a.core-test'])
        loop.command('check', ['a.core-test'], {'repair_stale': True})
        self.assertNotIn('repair-stale', self.sent[0])
        self.assertIn(':repair-stale true}', self.sent[1])
        self.assertEqual({'repeat': 1, 'slowest': 5, 'perf': False, 'repair_stale': True},
                         cli.check_options(cli.parse(['--repair-stale', 'check', 'a.core-test'])))
        text = cli.render_stale({'stale': {'repaired': [{'ns': 'a.core', 'var': 'render', 'was': None,
                                                         'now': "#'a.render/render"}]}})
        self.assertEqual("test-focus: repaired a.core/render: unmapped -> #'a.render/render\n", text)

    # INTENT-TEST: LOOP-LEAK-VERDICT-010
    def test_fail_on_leak_reaches_the_runner_only_when_asked(self):
        loop = self.loop({'status': 'pass', 'counts': {'tests': 1}})
        loop.command('check', ['a.core-test'])
        loop.command('check', ['a.core-test'], {'fail_on_leak': True})
        self.assertNotIn('fail-on-leak', self.sent[0])
        self.assertIn(':fail-on-leak true}', self.sent[1])
        self.assertTrue(cli.check_options(cli.parse(['--fail-on-leak', 'check', 'a.core-test']))['fail_on_leak'])


class LeakRenderTest(unittest.TestCase):
    RECEIPT = {'status': 'fail', 'stage': 'probe', 'counts': {'tests': 2, 'fail': 1, 'error': 0},
               'leak-count': 1, 'leaks-omitted': 0, 'leak-check-ms': 0.02, 'leak-checked': 2,
               'leaks': [{'test': 'a.render-test/never-renders-on-ui-thread',
                          'pools': {'send-off': {'submitted': 2, 'in-flight': 1}},
                          'threads': [{'name': 'clojure-agent-send-off-pool-3', 'state': 'RUNNABLE',
                                       'at': 'a.render/run-current-render! (render.clj:168)'}]}],
               'failures': [{'kind': 'fail', 'test': 'a.render-test/keeps-previous-image',
                             'at': 'test/a/render_test.clj:40', 'message': 'the previous image stays up',
                             'contaminated-by': 'a.render-test/never-renders-on-ui-thread',
                             'contaminated-in-flight': 1}],
               'failures-omitted': 0}

    # INTENT-TEST: LOOP-LEAK-REPORT-009
    def test_leaks_render_to_stderr_only(self):
        text = cli.render_check(self.RECEIPT)
        self.assertIn('test-focus: LEAKS 1 -- background work still running when a test returned', text)
        self.assertIn('  LEAK a.render-test/never-renders-on-ui-thread  send-off: 1 in flight of 2 submitted', text)
        self.assertIn('    running: clojure-agent-send-off-pool-3 at a.render/run-current-render! (render.clj:168)',
                      text)
        passing = cli.render_check(dict(self.RECEIPT, status='pass', failures=[], counts={'tests': 2}))
        self.assertIn('LEAKS 1', passing, 'a leak is reported on a passing check too')

    # INTENT-TEST: LOOP-LEAK-REPORT-009
    def test_a_clean_check_has_no_leak_block(self):
        self.assertEqual('', cli.render_leaks({'status': 'pass', 'leak-count': 0, 'leaks': []}))
        self.assertEqual('', cli.render_leaks({'status': 'pass'}), 'an older runner without leak fields')

    # INTENT-TEST: LOOP-LEAK-VERDICT-010
    def test_a_contaminated_failure_names_the_suspect(self):
        text = cli.render_failures(self.RECEIPT)
        self.assertIn('  leak:     possibly by a.render-test/never-renders-on-ui-thread '
                      '(1 task(s) still in flight when this test started)', text)


# ---------------------------------------------------------------- ks-216, ks-mn0, ks-wzy

def timing(test, outcome='pass', ms=1.0):
    return {'test': test, 'ms': ms, 'outcome': outcome}


def run_receipt(status, *timings, **extra):
    fail = sum(t['outcome'] == 'fail' for t in timings)
    error = sum(t['outcome'] == 'error' for t in timings)
    return dict({'status': status, 'stage': 'probe', 'path': '/r/%s.edn' % status,
                 'counts': {'tests': len(timings), 'fail': fail, 'error': error},
                 'slowest': sorted(timings, key=lambda t: -t['ms'])[:5],
                 'test-timings': list(timings)}, **extra)


class ScriptedCheckTest(Workspace):
    """A Loop whose runner answers from a script, one receipt per check! call."""

    def loop(self, *answers, on_call=None):
        loop = cli.Loop(self.root, ':test', {}, False)
        session = dict(record(self.root, os.getpid()), aliases=':test',
                       environment=cli.environment_fingerprint(self.root))
        loop.load_session = lambda: (session, None)
        self.sent = []
        script = list(answers)

        def evaluate(session, expression, budget=None):
            self.sent.append(expression)
            if on_call:
                on_call(len(self.sent))
            return dict(script.pop(0))
        loop.evaluate = evaluate
        return loop


class ReceiptLoadSlowestTest(ScriptedCheckTest):
    def invoke_check(self, answer, *args, loads=({'load_1m': 2.4, 'cpus': 8, 'per_core': 0.3},
                                                 {'load_1m': 2.6, 'cpus': 8, 'per_core': 0.33})):
        loads = list(loads)
        answers = iter(answer if isinstance(answer, list) else [answer])
        err = io.StringIO()
        out = io.StringIO()
        with mock.patch.object(cli, 'load_per_core', lambda: loads.pop(0)), \
                mock.patch.object(cli.Loop, 'load_session', lambda loop: (self.session, None)), \
                mock.patch.object(cli.Loop, 'evaluate', lambda loop, s, e, budget=None: self.sent.append(e) or dict(next(answers))), \
                redirect_stdout(out), redirect_stderr(err):
            code = cli.main(['--root', str(self.root), *args])
        return json.loads(out.getvalue().strip().splitlines()[-1]), code, err.getvalue()

    def setUp(self):
        super().setUp()
        self.sent = []
        self.session = dict(record(self.root, os.getpid()), aliases=':test',
                            environment=cli.environment_fingerprint(self.root))

    # INTENT-TEST: LOOP-NESTED-PROBE-022
    # INTENT-TEST: LOOP-CLI-DIAGNOSTICS-026
    def test_nested_probe_guidance_is_printed_once_and_the_jvm_stays_usable(self):
        guidance = ('these tests start their own Kaocha run; only the cold gate gives a verdict: '
                    'clojure -J-Xms64m -J-Xmx512m -M:test')
        for failures in ([], [{'test': 'a.core-test/example', 'kind': 'fail', 'message': 'assertion failed'}]):
            with self.subTest(failures=failures):
                answer = run_receipt('unknown', timing('a.core-test/example', 'fail'),
                                     stage='nested-probe', error=guidance, failures=failures,
                                     **{'nested-probe-refusals': 1})
                receipt, code, err = self.invoke_check(answer, 'check', 'a.core-test')
                self.assertEqual(('unknown', 'nested-probe', 2), (receipt['status'], receipt['stage'], code))
                self.assertEqual(1, receipt['nested-probe-refusals'])
                self.assertEqual(1, receipt['counts']['fail'])
                self.assertEqual(1, err.count(guidance))
                self.assertIn('test-focus: ' + guidance, err.splitlines())
                self.assertFalse((self.run_dir / 'tainted').exists())
                following, code, _ = self.invoke_check(run_receipt('pass', timing('a.core-test/example')),
                                                       'check', 'a.core-test')
                self.assertEqual(('pass', 0), (following['status'], code))

    # INTENT-TEST: LOOP-NESTED-PROBE-022
    def test_nested_probe_in_the_final_repeat_iteration_exits_unknown(self):
        passed = run_receipt('pass', timing('a.core-test/example'))
        refused = dict(passed, status='unknown', stage='nested-probe', exit=2, **{'nested-probe-refusals': 1})
        receipt, code, _ = self.invoke_check([passed, refused], '--repeat', '2', 'check', 'a.core-test')
        self.assertEqual(('unknown', 'nested-probe', 2), (receipt['status'], receipt['stage'], code))
        self.assertEqual(('incomplete', 2), (receipt['repeat']['verdict'], receipt['repeat']['runs']))
        self.assertEqual(1, receipt['nested-probe-refusals'])

    # INTENT-TEST: LOOP-RECEIPT-LOAD-SLOWEST-006
    def test_a_check_receipt_records_load_at_start_and_end_and_the_slowest_tests(self):
        answer = run_receipt('pass', timing('a.core-test/quick', ms=1.2), timing('a.core-test/slow', ms=812.4))
        answer.pop('test-timings')
        receipt, code, err = self.invoke_check(answer, 'check', 'a.core-test')
        self.assertEqual(0, code)
        self.assertEqual((2.4, 8, 0.3, 2.6), (receipt['load_1m'], receipt['cpus'], receipt['per_core'],
                                               receipt['load_1m_end']))
        self.assertEqual('a.core-test/slow', receipt['slowest'][0]['test'])
        for key in ('status', 'counts', 'checks', 'wall_s', 'queue_s', 'source', 'generation',
                    'verification_complete', 'wrapper_receipt'):
            self.assertIn(key, receipt, 'existing fields are kept: ' + key)
        wrapper = json.loads(Path(receipt['wrapper_receipt']).read_text())
        self.assertEqual(2.6, wrapper['load_1m_end'], 'the wrapper receipt carries the same fields')
        self.assertEqual('test-focus: load 2.4 on 8 cpus (0.3/core), 2.6 at end; slowest a.core-test/slow 812.4 ms\n',
                         err, 'a passing check prints exactly one line')
        self.assertIn(':slowest 5', self.sent[0])

    # INTENT-TEST: LOOP-RECEIPT-LOAD-SLOWEST-006
    def test_a_refused_check_still_records_the_load(self):
        receipt, code, err = self.invoke_check({}, 'check', 'a.core-test/x y')
        self.assertEqual(('unknown', 2), (receipt['status'], code))
        self.assertEqual(2.4, receipt['load_1m'])
        self.assertTrue(err.startswith('test-focus: load 2.4 on 8 cpus'))
        status, _, _ = self.invoke_check({}, 'status')
        self.assertNotIn('load_1m', status, 'only check receipts carry the load')

    # INTENT-TEST: LOOP-RECEIPT-LOAD-SLOWEST-006
    def test_slowest_n_is_passed_to_the_runner_and_bounded(self):
        self.invoke_check(run_receipt('pass', timing('a/b')), '--slowest', '12', 'check', 'a.core-test')
        self.assertIn(':slowest 12', self.sent[-1])
        for bad in ('51', 'x', '-1'):
            receipt, code, _ = self.invoke_check({}, '--slowest', bad, 'check', 'a.core-test')
            self.assertEqual(('unknown', 2), (receipt['status'], code), bad)
            self.assertIn('--slowest', receipt['error'])

    # INTENT-TEST: LOOP-RECEIPT-LOAD-SLOWEST-006
    def test_the_load_line_flags_a_busy_machine_and_an_unknown_load(self):
        busy = cli.render_load_line({'load_1m': 40.0, 'cpus': 8, 'per_core': 5.0, 'load_1m_end': 41.0})
        self.assertEqual('test-focus: load 40.0 on 8 cpus (5.0/core), 41.0 at end '
                         '[busy: timings measure the machine]\n', busy)
        self.assertEqual('test-focus: load unknown\n', cli.render_load_line({'load_1m': None, 'cpus': 8}))
        failed = cli.render_check(dict(RenderFailuresTest.RECEIPT, load_1m=1.0, cpus=8, per_core=0.12))
        self.assertTrue(failed.startswith('test-focus: load 1.0 on 8 cpus (0.12/core)\ntest-focus: FAIL'),
                        'the load line comes first, then the failure block')


class RepeatTest(ScriptedCheckTest):
    A, B = 'a.core-test/steady', 'a.core-test/wobbly'

    # INTENT-TEST: LOOP-REPEAT-007
    def test_a_test_that_passes_and_fails_across_runs_is_flaky(self):
        loop = self.loop(run_receipt('pass', timing(self.A), timing(self.B)),
                         run_receipt('fail', timing(self.A), timing(self.B, 'fail'),
                                     failures=[{'kind': 'fail', 'test': self.B}]),
                         run_receipt('pass', timing(self.A), timing(self.B)))
        receipt = loop.command('check', ['a.core-test'], {'repeat': 3})
        rep = receipt['repeat']
        self.assertEqual(('fail', 'flaky'), (receipt['status'], rep['verdict']))
        self.assertEqual([{'test': self.B, 'runs': 3, 'pass': 2, 'fail': 1, 'error': 0, 'verdict': 'flaky'},
                          {'test': self.A, 'runs': 3, 'pass': 3, 'fail': 0, 'error': 0, 'verdict': 'stable-pass'}],
                         rep['tally'], 'flaky rows first')
        self.assertEqual((3, 3, 1, 0, 1), (rep['requested'], rep['runs'], rep['flaky'], rep['stable_fail'],
                                           rep['stable_pass']))
        self.assertEqual(self.B, receipt['failures'][0]['test'], 'top-level fields are the first failing run')
        self.assertEqual('/r/fail.edn', receipt['path'])
        self.assertNotIn('test-timings', receipt, 'per-run timings are folded into the tally')
        self.assertIn(':reload true', self.sent[0])
        self.assertTrue(all(':reload false' in s and ':timings true' in s for s in self.sent[1:]),
                        'only the first run reloads when no file changes')
        self.assertEqual([True, False, False], [r['reloaded'] for r in rep['per_run']])
        self.assertFalse(loop.taint.exists())
        text = cli.render_repeat(receipt)
        self.assertIn('test-focus: REPEAT 3 of 3 runs -- flaky (1 flaky, 0 stable-fail, 1 stable-pass)', text)
        self.assertIn('  flaky       a.core-test/wobbly  2/3 pass', text)
        self.assertNotIn('steady', text, 'stable passes are counted, not listed')

    # INTENT-TEST: LOOP-REPEAT-007
    def test_every_run_passing_is_stable_pass_and_every_run_failing_is_stable_fail(self):
        ok = self.loop(*[run_receipt('pass', timing(self.A))] * 4).command('check', ['a.core-test'], {'repeat': 4})
        self.assertEqual(('pass', 'stable-pass', 4), (ok['status'], ok['repeat']['verdict'], ok['repeat']['runs']))
        bad = self.loop(*[run_receipt('fail', timing(self.A), timing(self.B, 'error'))] * 2).command(
            'check', ['a.core-test'], {'repeat': 2})
        self.assertEqual(('fail', 'stable-fail'), (bad['status'], bad['repeat']['verdict']))
        self.assertEqual({'test': self.B, 'runs': 2, 'pass': 0, 'fail': 0, 'error': 2, 'verdict': 'stable-fail'},
                         bad['repeat']['tally'][0])

    # INTENT-TEST: LOOP-REPEAT-007
    def test_a_file_change_between_runs_reloads_and_makes_the_result_stale(self):
        src = self.root / 'src'
        src.mkdir()

        def edit(call):
            if call == 1:
                (src / 'a.clj').write_text('(ns a)')
        loop = self.loop(*[run_receipt('pass', timing(self.A))] * 3, on_call=edit)
        receipt = loop.command('check', ['a.core-test'], {'repeat': 3})
        self.assertEqual('stale', receipt['status'])
        self.assertTrue(receipt['repeat']['source_changed'])
        self.assertEqual('stale', receipt['repeat']['per_run'][0]['status'], 'run 1 saw its files change')
        self.assertEqual('stable-pass', receipt['repeat']['verdict'], 'a stale run is not a flake')
        self.assertEqual([True, True, False], [r['reloaded'] for r in receipt['repeat']['per_run']],
                         'an edit during run 1 is reloaded before run 2, then not again')

    # INTENT-TEST: LOOP-REPEAT-007
    def test_a_change_between_runs_triggers_a_reload(self):
        src = self.root / 'src'
        src.mkdir()
        loop = self.loop(*[run_receipt('pass', timing(self.A))] * 3)
        original = loop.run_once

        def run_once(*args):
            result = original(*args)
            if len(self.sent) == 1:
                (src / 'a.clj').write_text('(ns a)')   # edited after run 1 finished
            return result
        loop.run_once = run_once
        receipt = loop.command('check', ['a.core-test'], {'repeat': 3})
        self.assertEqual([True, True, False], [r['reloaded'] for r in receipt['repeat']['per_run']])
        self.assertEqual('stale', receipt['status'], 'the tally spans two versions of the code')
        self.assertIn('source files changed between runs', cli.render_repeat(receipt))

    # INTENT-TEST: LOOP-REPEAT-007
    def test_a_run_without_test_results_stops_the_repeat(self):
        reload_fail = {'status': 'fail', 'stage': 'reload', 'error': 'EOF', 'jvm-usable': True,
                       'failures': [{'kind': 'load', 'test': 'a.core'}]}
        loop = self.loop(run_receipt('pass', timing(self.A)), reload_fail, run_receipt('pass', timing(self.A)))
        receipt = loop.command('check', ['a.core-test'], {'repeat': 3})
        self.assertEqual(('fail', 'reload', 'incomplete'), (receipt['status'], receipt['stage'],
                                                            receipt['repeat']['verdict']))
        self.assertEqual(2, len(self.sent), 'no third run after a broken one')
        unknown = self.loop({'status': 'unknown', 'stage': 'probe'}).command('check', ['a.core-test'], {'repeat': 5})
        self.assertEqual(('unknown', 'incomplete'), (unknown['status'], unknown['repeat']['verdict']))
        self.assertTrue((self.run_dir / 'tainted').exists(), 'a non-terminal run still taints')

    # INTENT-TEST: LOOP-NESTED-PROBE-022
    def test_nested_probe_stops_repeat_with_unknown_even_after_an_assertion_failure(self):
        failed = run_receipt('fail', timing(self.A, 'fail'))
        nested = run_receipt('unknown', timing(self.A, 'fail'), stage='nested-probe',
                             **{'nested-probe-refusals': 1})
        receipt = self.loop(failed, nested).command('check', ['a.core-test'], {'repeat': 3})
        self.assertEqual(('unknown', 'nested-probe', 'incomplete'),
                         (receipt['status'], receipt['stage'], receipt['repeat']['verdict']))
        self.assertEqual(2, len(self.sent))
        self.assertFalse((self.run_dir / 'tainted').exists())

    # INTENT-TEST: LOOP-REPEAT-007
    def test_repeat_is_bounded(self):
        for bad in (0, 51):
            with self.assertRaisesRegex(RuntimeError, '--repeat must be a whole number from 1 to 50'):
                self.loop().command('check', ['a.core-test'], {'repeat': bad})
        self.assertEqual([], self.sent)
        receipt = self.loop(run_receipt('pass', timing(self.A))).command('check', ['a.core-test'], {'repeat': 1})
        self.assertNotIn('repeat', receipt, 'one run is an ordinary check')
        self.assertIn(':timings false', self.sent[0])


class PerfModeTest(ScriptedCheckTest):
    # INTENT-TEST: LOOP-PERF-MODE-008
    def test_perf_may_name_no_namespace_and_asks_the_runner_for_perf_tests(self):
        answer = run_receipt('pass', timing('a.render-test/big', ms=900.0))
        answer['perf-tests'] = answer.pop('test-timings')
        receipt = self.loop(answer).command('check', [], {'perf': True})
        self.assertEqual('pass', receipt['status'])
        self.assertIn('/check! [] {:reload true :perf true', self.sent[0])
        self.assertEqual('test-focus: PERF -- 1 timing tests\n       900.0 ms  pass    a.render-test/big\n',
                         cli.render_perf(receipt))
        with self.assertRaisesRegex(RuntimeError, 'test namespaces'):
            self.loop().command('check', [], {})

    # INTENT-TEST: LOOP-PERF-MODE-008
    def test_no_perf_tests_is_a_focus_refusal_that_keeps_the_jvm_warm(self):
        loop = self.loop({'status': 'fail', 'stage': 'focus', 'error': 'no ^:perf test vars in: a.core-test',
                          'perf-selected': []})
        receipt = loop.command('check', ['a.core-test'], {'perf': True})
        self.assertEqual('focus', receipt['stage'])
        self.assertFalse(loop.taint.exists())
        self.assertIn('no ^:perf test vars', cli.render_check(receipt))


class TestFocusOptionsTest(unittest.TestCase):
    def run_focus(self, *args):
        with tempfile.TemporaryDirectory() as tmp:
            focus, log = fake_focus(tmp, '{"status": "ready"}')
            done = subprocess.run([focus, '--root', '.', *args], capture_output=True, text=True, timeout=30)
            return done, log.read_text().splitlines()

    # INTENT-TEST: LOOP-REPEAT-007
    def test_repeat_and_slowest_reach_only_the_check(self):
        done, calls = self.run_focus('--repeat', '3', 'a.core-test', '--slowest', '9')
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual(['--root . status', '--root . --repeat 3 --slowest 9 check a.core-test'], calls)

    # INTENT-TEST: LOOP-LEAK-VERDICT-010
    def test_fail_on_leak_reaches_only_the_check(self):
        done, calls = self.run_focus('--fail-on-leak', 'a.core-test')
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual(['--root . status', '--root . --fail-on-leak check a.core-test'], calls)

    # INTENT-TEST: LOOP-STALE-REPAIR-012
    def test_repair_stale_reaches_only_the_check(self):
        done, calls = self.run_focus('--repair-stale', 'a.core-test')
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual(['--root . status', '--root . --repair-stale check a.core-test'], calls)

    # INTENT-TEST: LOOP-PERF-MODE-008
    def test_perf_prints_the_load_first_and_needs_no_namespace(self):
        done, calls = self.run_focus('--perf')
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual(['--root . status', '--root . --perf check'], calls)
        first = done.stderr.splitlines()[0]
        self.assertRegex(first, r'^test-focus: --perf; load averages [0-9.]+[ ,]+[0-9.]+[ ,]+[0-9.]+ on \d+ cpus, before the run$')
        # From an empty directory: run from a checkout with a recorded warm JVM (this repo's
        # own, while it is being developed), a bare test-focus rightly uses it (LOOP-USAGE-015).
        with tempfile.TemporaryDirectory() as empty:
            refused = subprocess.run([str(SCRIPT.parent / 'test-focus')], cwd=empty,
                                     capture_output=True, text=True, timeout=30)
        self.assertEqual(2, refused.returncode)
        self.assertIn('--root', refused.stderr)


class ApprovedLoopContractsTest(Workspace):
    def guarded_scripts(self):
        bin_dir = self.root / 'bin'
        bin_dir.mkdir(exist_ok=True)
        for name in ('test-focus', 'warm-jvm', 'sublime-loop'):
            path = bin_dir / name
            path.write_text((SCRIPT.parent / name).read_text())
            path.chmod(0o755)
        shutil.copy2(SCRIPT.with_name('sublime_stats.py'), bin_dir)
        # Any attempted client/JVM call fails loudly; real scripts only see a temp root.
        for name in ('clojure', 'clj-nrepl-eval', 'java'):
            path = bin_dir / name
            path.write_text('#!/bin/sh\necho FORBIDDEN-JVM >&2\nexit 99\n')
            path.chmod(0o755)
        return bin_dir

    # INTENT-TEST: LOOP-USAGE-015
    def test_help_never_starts_a_jvm(self):
        bin_dir = self.guarded_scripts()
        # Wrappers must not even call status: substitute a loud engine.
        engine = bin_dir / 'sublime-loop'
        real_engine = engine.read_text()
        for name in ('sublime-loop', 'test-focus', 'warm-jvm'):
            engine.write_text(real_engine if name == 'sublime-loop' else
                              '#!/bin/sh\necho FORBIDDEN-ENGINE >&2\nexit 99\n')
            for args in (['--help'], ['-h'], ['--root', str(self.root), 'check', '--help'],
                         ['--root', '--help'], ['--bad-flag', '-h']):
                with self.subTest(script=name, args=args):
                    done = subprocess.run([str(bin_dir / name), *args], cwd=self.root,
                                          env=dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ['PATH']),
                                          capture_output=True, text=True, timeout=10)
                    self.assertEqual(0, done.returncode, done.stderr)
                    self.assertIn('usage', done.stdout.lower())
                    self.assertNotIn('FORBIDDEN', done.stderr)
                    if name != 'sublime-loop':
                        # The wrappers print their own header, with the comment marker
                        # stripped. A help text that silently lost its body (the one-line
                        # sed block BSD sed refuses) would still say "Usage:".
                        self.assertIn('docs/SETUP.md', done.stdout)
                        self.assertNotIn('\n#', '\n' + done.stdout)
        self.assertEqual([], list(self.run_dir.iterdir()))

    # INTENT-TEST: LOOP-USAGE-015
    def test_missing_root_is_refused_without_a_jvm(self):
        bin_dir = self.guarded_scripts()
        (bin_dir / 'sublime-loop').write_text('#!/bin/sh\necho FORBIDDEN-ENGINE >&2\nexit 99\n')
        for name in ('test-focus', 'warm-jvm'):
            with self.subTest(script=name):
                done = subprocess.run([str(bin_dir / name), 'a.core-test'], cwd=self.root,
                                      capture_output=True, text=True, timeout=10)
                self.assertEqual(2, done.returncode, done.stderr)
                self.assertIn('--root', done.stderr)
                self.assertIn(self.shell_cwd(), done.stderr)
                self.assertNotIn('FORBIDDEN', done.stderr)

    # INTENT-TEST: LOOP-RUN-BUDGET-016
    def test_run_budget_scales_with_load_and_is_capped(self):
        for load, seconds in ((0, 120), (2, 360), (100, 600), (None, 240)):
            self.assertEqual(seconds, cli.run_budget(load)['seconds'])
            self.assertEqual('scaled', cli.run_budget(load)['source'])
        # The cap is the promised 600 s, not whatever the liveness probe's scale ceiling
        # happens to be: a probe constant may never move the run budget's cap.
        self.assertEqual(600, cli.RUN_MAX_S)
        with mock.patch.object(cli, 'PROBE_SCALE_MAX', 2.0):
            self.assertEqual(600, cli.run_budget(100)['seconds'])
            self.assertEqual(360, cli.run_budget(2)['seconds'])

    def timeout_check(self, timeout=None):
        session = dict(record(self.root, 123), aliases=':test', jvm_commit='old-jvm',
                       environment=cli.environment_fingerprint(self.root))
        calls = []
        real_run = cli.subprocess.run
        loads = iter([{'load_1m': 16, 'cpus': 8, 'per_core': 2},
                      {'load_1m': 24, 'cpus': 8, 'per_core': 3}])
        def no_answer(command, **kwargs):
            if command[0] == 'git':
                return real_run(command, **kwargs)
            calls.append((command, kwargs))
            raise subprocess.TimeoutExpired(command, kwargs['timeout'])
        out = io.StringIO()
        with mock.patch.object(cli.Loop, 'load_session', return_value=(session, None)), \
                mock.patch.object(cli, 'load_per_core', side_effect=lambda: next(loads)), \
                mock.patch.object(cli.subprocess, 'run', side_effect=no_answer), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            args = ['--root', str(self.root), 'check', 'a.core-test']
            if timeout is not None:
                args += ['--timeout', str(timeout)]
            code = cli.main(args)
        return json.loads(out.getvalue()), code, calls

    # INTENT-TEST: LOOP-RUN-BUDGET-016
    def test_explicit_timeout_wins_and_is_reported(self):
        receipt, code, calls = self.timeout_check(17)
        self.assertEqual(2, code)
        self.assertEqual({'seconds': 17, 'source': 'explicit', 'per_core_start': 2,
                          'per_core_end': 3}, receipt['run_budget'])
        self.assertEqual(20, calls[0][1]['timeout'])
        self.assertIn('17000', calls[0][0])
        with tempfile.TemporaryDirectory() as tmp:
            focus, log = fake_focus(tmp, '{"status": "ready"}')
            done = subprocess.run([focus, '--root', '.', '--timeout', '17', 'a.core-test'],
                                  capture_output=True, text=True)
            self.assertEqual(0, done.returncode, done.stderr)
            self.assertEqual(['--root . status', '--root . --timeout 17 check a.core-test'],
                             log.read_text().splitlines())
        bin_dir = self.guarded_scripts()
        (bin_dir / 'sublime-loop').write_text('#!/bin/sh\necho FORBIDDEN-ENGINE >&2\nexit 99\n')
        for value in ('0', '-1', 'oops', 'nan', 'inf'):
            for script in (bin_dir / 'test-focus', SCRIPT):
                done = subprocess.run([str(script), '--root', str(self.root), '--timeout', value,
                                       'check', 'a.core-test'], capture_output=True, text=True)
                self.assertEqual(2, done.returncode)
                self.assertIn('--timeout', done.stderr)
                self.assertNotIn('FORBIDDEN', done.stderr)

    # INTENT-TEST: LOOP-RUN-BUDGET-016
    def test_a_run_timeout_receipt_names_its_budget_and_load(self):
        receipt, code, calls = self.timeout_check()
        self.assertEqual(2, code)
        self.assertEqual('unknown', receipt['status'])
        self.assertEqual({'seconds': 360, 'source': 'scaled', 'per_core_start': 2,
                          'per_core_end': 3}, receipt['run_budget'])
        self.assertEqual(363, calls[0][1]['timeout'])

    # INTENT-TEST: LOOP-RUNNER-VERSION-017
    @unittest.skipUnless(shutil.which('git'), 'git is required')
    def test_receipt_carries_runner_commits(self):
        receipt, code = self.invoke('status')
        commit = subprocess.check_output(['git', '-C', str(cli.LIBRARY), 'rev-parse', '--short', 'HEAD'], text=True).strip()
        self.assertEqual(commit, receipt['runner']['commit'])
        # Whether THIS checkout is dirty is not asserted here: re-reading the same git call
        # would only prove the call is deterministic. dirty is answered below, on a checkout
        # the test itself makes clean and then dirties.
        self.assertIsInstance(receipt['runner']['dirty'], bool)
        self.assertIsNone(receipt['runner']['jvm_commit'])
        self.assertEqual(2, code)
        # Receipt assembly reads the persisted JVM version, not the script version.
        session = dict(record(self.root, 123), jvm_commit='older-commit')
        with mock.patch.object(cli.Loop, 'load_session', return_value=(session, None)):
            receipt, code = self.invoke('status')
        self.assertEqual('older-commit', receipt['runner']['jvm_commit'])
        with mock.patch.object(cli, 'LIBRARY', self.root), mock.patch.object(cli, 'RUNNER_GIT_CACHE', {}):
            receipt, _ = self.invoke('status')
        self.assertIsNone(receipt['runner']['commit'])
        self.assertIsNone(receipt['runner']['dirty'])

        # Startup snapshots the script commit into the durable ownership record.
        loop = cli.Loop(self.root, ':test', {})
        loop.load_session = lambda: (None, None)
        def spawn(command, **kwargs):
            self.write_session(dict(record(self.root, 123, generation=kwargs['env']['DEV_LOOP_GENERATION'])))
            return mock.Mock()
        with mock.patch.object(cli, 'session_owner', return_value={}), \
                mock.patch.object(cli.subprocess, 'Popen', side_effect=spawn), \
                mock.patch.object(cli.shutil, 'which', return_value='/fake/client'), \
                mock.patch.object(cli, 'runner_version', return_value={'commit': 'boot-commit'}), \
                mock.patch.object(loop, 'attest'):
            loop.boot()
        self.assertEqual('boot-commit', json.loads(loop.session_path.read_text())['jvm_commit'])
        # Clean and dirty are proven on a checkout this test owns and controls: it commits
        # everything (so clean is clean by construction), then edits one tracked file and
        # adds one untracked file. Nothing here re-reads the call under test.
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp).resolve()
            (checkout / 'deps.edn').write_text('{}')
            subprocess.run(['git', 'init', '-q', str(checkout)], check=True)
            subprocess.run(['git', '-C', str(checkout), 'add', '.'], check=True)
            subprocess.run(['git', '-C', str(checkout), '-c', 'user.name=Test', '-c',
                            'user.email=test@example.com', 'commit', '-qm', 'fixture'], check=True)
            with mock.patch.object(cli, 'LIBRARY', checkout), mock.patch.object(cli, 'RUNNER_GIT_CACHE', {}):
                self.assertFalse(cli.runner_version()['dirty'], 'everything committed')
                self.assertIsNotNone(cli.runner_version()['commit'])
            (checkout / 'deps.edn').write_text('{:paths ["src"]}')
            with mock.patch.object(cli, 'LIBRARY', checkout), mock.patch.object(cli, 'RUNNER_GIT_CACHE', {}):
                self.assertTrue(cli.runner_version()['dirty'], 'a tracked file was edited')
            subprocess.run(['git', '-C', str(checkout), 'checkout', '-q', '--', 'deps.edn'], check=True)
            (checkout / 'stray.txt').write_text('x')
            with mock.patch.object(cli, 'LIBRARY', checkout), mock.patch.object(cli, 'RUNNER_GIT_CACHE', {}):
                self.assertTrue(cli.runner_version()['dirty'], 'an untracked file was added')

    # INTENT-TEST: LOOP-RUNNER-VERSION-017
    @unittest.skipUnless(shutil.which('git'), 'git is required')
    def test_the_library_git_state_is_read_once_per_process(self):
        real_run = cli.subprocess.run
        git_calls = []

        def counting(command, **kwargs):
            if command and command[0] == 'git':
                git_calls.append(tuple(command))
            return real_run(command, **kwargs)
        with mock.patch.object(cli, 'RUNNER_GIT_CACHE', {}), \
                mock.patch.object(cli.subprocess, 'run', side_effect=counting):
            first = cli.runner_version()
            second = cli.runner_version('older-commit')
        self.assertEqual(2, len(git_calls), 'rev-parse and status, once each: %s' % (git_calls,))
        self.assertEqual(first['commit'], second['commit'])
        self.assertEqual(first['dirty'], second['dirty'])
        self.assertEqual('older-commit', second['jvm_commit'])

    # INTENT-TEST: LOOP-RUNNER-VERSION-017
    def test_a_jvm_on_older_code_warns_and_keeps_the_verdict(self):
        with mock.patch.object(cli, 'runner_git_facts', return_value={'commit': 'abc1234', 'status': ''}):
            runner = cli.runner_version('older-commit')
        self.assertTrue(runner['drift'])
        with tempfile.TemporaryDirectory() as tmp:
            focus, _ = fake_focus(tmp, '{"status": "ready"}')
            engine = Path(focus).parent / 'sublime-loop'
            engine.write_text(engine.read_text().replace('{"status": "pass"}', json.dumps({
                'status': 'pass', 'counts': {'tests': 1}, 'runner': runner})))
            done = subprocess.run([focus, '--root', '.', 'a.core-test'], capture_output=True, text=True)
            self.assertEqual(0, done.returncode)
            self.assertEqual(1, len(done.stderr.splitlines()))
            self.assertIn(runner['commit'], done.stderr)
            self.assertIn('older-commit', done.stderr)
            self.assertIn('sublime-loop', done.stderr)
            self.assertIn('down', done.stderr)
            self.assertIn('up', done.stderr)
            self.assertEqual({'tests': 1}, json.loads(done.stdout)['counts'])

    # INTENT-TEST: LOOP-RUNNER-VERSION-017
    def test_unknown_jvm_commit_is_not_drift(self):
        runner = cli.runner_version()
        self.assertFalse(runner['drift'])
        self.assertIsNone(runner['jvm_commit'])
        self.assertNotIn('pin', runner)
        self.assertFalse(cli.runner_version(runner['commit'])['drift'])

    # INTENT-TEST: LOOP-RUNNER-VERSION-017
    def test_a_receipt_the_drift_note_cannot_read_still_reaches_stdout(self):
        """The drift note is a note. A receipt it cannot read -- not an object, a non-object
        runner, too long for one argument -- may never cost the receipt, the stderr block or
        the check's own exit code."""
        bin_dir = self.guarded_scripts()
        engine = bin_dir / 'sublime-loop'
        for body, rc in (('[1, 2]', 0), ('"just a string"', 0), ('null', 0), ('not json at all', 0),
                         ('{"status": "fail", "runner": "a string, not an object"}', 1)):
            with self.subTest(receipt=body):
                engine.write_text('#!/bin/sh\ncase "$*" in\n  *status) echo \'{"status": "ready"}\' ;;\n'
                                  '  *check*) echo \'' + body + '\'; echo BLOCK >&2; exit ' + str(rc) + ' ;;\n'
                                  '  *) exit 99 ;;\nesac\n')
                engine.chmod(0o755)
                done = subprocess.run([str(bin_dir / 'test-focus'), '--root', str(self.root), 'a.core-test'],
                                      cwd=self.root, capture_output=True, text=True, timeout=30)
                self.assertEqual(rc, done.returncode, done.stderr)
                self.assertEqual(body + '\n', done.stdout, 'stdout carries exactly the receipt')
                self.assertIn('BLOCK', done.stderr, 'the stderr block survives')
                self.assertNotIn('Traceback', done.stderr)
        # A receipt longer than a single argument may be (Linux MAX_ARG_STRLEN is 128 KiB):
        # the JSON goes to the note on stdin, so size cannot turn a pass into an error.
        engine.write_text('#!/bin/sh\ncase "$*" in\n  *status) echo \'{"status": "ready"}\' ;;\n'
                          '  *check*) python3 -c \'import json; print(json.dumps('
                          '{"status": "pass", "counts": {"tests": 1}, "pad": "x" * 200000}))\' ;;\n'
                          '  *) exit 99 ;;\nesac\n')
        engine.chmod(0o755)
        done = subprocess.run([str(bin_dir / 'test-focus'), '--root', str(self.root), 'a.core-test'],
                              cwd=self.root, capture_output=True, text=True, timeout=30)
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual('pass', json.loads(done.stdout)['status'])
        self.assertEqual(200000, len(json.loads(done.stdout)['pad']))

    # INTENT-TEST: LOOP-USAGE-015
    # INTENT-TEST: LOOP-PROBE-UNVERIFIED-003
    def test_a_bare_test_focus_never_cold_starts_on_a_stale_or_unverified_record(self):
        """Without --root the recorded warm JVM is the only authority for the directory. A
        record that turns out stale (its process is gone) or unverified (alive, owns its
        port, does not answer nREPL) is refused with exit 2; neither may imply a cold start
        in the current directory, which is how the stray-JVM scar happened."""
        bin_dir = self.guarded_scripts()
        guarded = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ['PATH'])
        # Stale: the real engine archives the dead record and reports stopped.
        self.write_session(record(self.root, dead_pid()))
        done = subprocess.run([str(bin_dir / 'test-focus'), 'a.core-test'], cwd=self.root,
                              env=guarded, capture_output=True, text=True, timeout=60)
        self.assertEqual(2, done.returncode, done.stderr)
        self.assertIn('--root', done.stderr)
        self.assertNotIn('COLD START', done.stderr)
        self.assertNotIn('FORBIDDEN', done.stderr + done.stdout)
        self.assertEqual(1, len(self.archives()), 'the stale record is archived, never trusted')
        self.assertFalse((self.run_dir / 'session.json').exists())
        # Unverified: recorded, proven ours, no nREPL answer. Reported, never replaced.
        self.write_session(record(self.root, 123))
        engine = bin_dir / 'sublime-loop'
        engine.write_text('#!/bin/sh\necho "$*" >> ' + str(self.root / 'calls') +
                          '\necho \'{"status": "unverified", "pid": 123}\'\nexit 2\n')
        engine.chmod(0o755)
        done = subprocess.run([str(bin_dir / 'test-focus'), 'a.core-test'], cwd=self.root,
                              env=guarded, capture_output=True, text=True, timeout=30)
        self.assertEqual(2, done.returncode)
        self.assertIn('UNVERIFIED', done.stderr)
        self.assertNotIn('COLD START', done.stderr)
        self.assertNotIn('FORBIDDEN', done.stderr + done.stdout)
        self.assertIn('"status": "unverified"', done.stdout)
        self.assertEqual(['--root ' + self.shell_cwd() + ' status'],
                         (self.root / 'calls').read_text().splitlines(),
                         'status only: no up, no check')

    # INTENT-TEST: LOOP-USAGE-015
    def test_bare_test_focus_uses_a_recorded_warm_jvm(self):
        bin_dir = self.guarded_scripts()
        log = self.root / 'calls'
        engine = bin_dir / 'sublime-loop'
        engine.write_text('#!/bin/sh\necho "$*" >> "' + str(log) +
                          '"\ncase "$*" in *status) echo \'{"status": "ready"}\';; '
                          '*check*) echo \'{"status": "pass"}\';; *) exit 99;; esac\n')
        self.write_session(record(self.root, 123))
        done = subprocess.run([str(bin_dir / 'test-focus'), 'a.core-test'], cwd=self.root,
                              capture_output=True, text=True)
        self.assertEqual(0, done.returncode, done.stderr)
        cwd = self.shell_cwd()
        self.assertEqual(['--root ' + cwd + ' status',
                          '--root ' + cwd + ' check a.core-test'], log.read_text().splitlines())
        self.assertNotIn('COLD START', done.stderr)

    # INTENT-TEST: LOOP-RUN-BUDGET-016
    def test_a_long_check_prints_progress(self):
        """Through the check path (run_once), the only caller that carries a run budget."""
        loop = cli.Loop(self.root, ':test', {})
        loop.run_budget = {'seconds': 600, 'source': 'explicit', 'per_core_start': 4}
        calls = []
        reported = threading.Event()
        class ProgressOutput(io.StringIO):
            def write(self, value):
                result = super().write(value)
                if self.getvalue().count('\n') >= 3:
                    reported.set()
                return result
        err = ProgressOutput()
        def slow_client(command, **kwargs):
            calls.append((command, kwargs))
            reported.wait(2)
            return mock.Mock(stdout='', stderr='')
        with mock.patch.object(cli, 'RUN_PROGRESS_AFTER_S', 0.02, create=True), \
                mock.patch.object(cli, 'RUN_PROGRESS_INTERVAL_S', 0.02, create=True), \
                mock.patch.object(cli.subprocess, 'run', side_effect=slow_client), redirect_stderr(err):
            with self.assertRaises(cli.NoReceipt):
                loop.run_once(record(self.root, os.getpid()), ['a.core-test'], True, False, 5, False)
        lines = err.getvalue().splitlines()
        self.assertGreaterEqual(len(lines), 3)
        for line in lines:
            self.assertIn('elapsed', line)
            self.assertIn('600', line)
            self.assertIn('budget', line)
        self.assertEqual(603, calls[0][1]['timeout'], 'the check waits its budget plus the margin')
        self.assertIn('600000', calls[0][0])

    # INTENT-TEST: LOOP-RUN-BUDGET-016
    def test_only_a_check_waits_the_run_budget_and_only_a_check_reports_progress(self):
        """Every other round trip -- an identity probe, a shutdown, anything added later --
        keeps the fixed 120 s wait and says nothing, even while a check budget is on the
        Loop: "the probe's budget is the run's budget" is a misreading of the rule."""
        loop = cli.Loop(self.root, ':test', {})
        loop.run_budget = {'seconds': 600, 'source': 'scaled', 'per_core_start': 4}
        calls = []
        def blocking_client(command, **kwargs):
            calls.append((command, kwargs))
            time.sleep(.1)
            return mock.Mock(stdout='', stderr='')
        err = io.StringIO()
        with mock.patch.object(cli, 'RUN_PROGRESS_AFTER_S', 0.01, create=True), \
                mock.patch.object(cli, 'RUN_PROGRESS_INTERVAL_S', 0.01, create=True), \
                mock.patch.object(cli.subprocess, 'run', side_effect=blocking_client), redirect_stderr(err):
            with self.assertRaises(cli.NoReceipt):
                loop.evaluate({'port': 123}, '(' + cli.RUNNER_NS + '/identity-data)')
        self.assertEqual(120, cli.DEFAULT_EVAL_TIMEOUT_S)
        self.assertEqual(123, calls[0][1]['timeout'], 'the fixed wait plus the margin, not the budget')
        self.assertIn('120000', calls[0][0])
        self.assertEqual('', err.getvalue(), 'no "check still running" line for a non-check call')
        # An explicit timeout (the liveness probe's own budget) still wins.
        calls.clear()
        with mock.patch.object(cli.subprocess, 'run', side_effect=blocking_client), redirect_stderr(io.StringIO()):
            with self.assertRaises(cli.NoReceipt):
                loop.evaluate({'port': 123}, '(probe)', timeout=20, margin=5)
        self.assertEqual(25, calls[0][1]['timeout'])

    # INTENT-TEST: LOOP-RUN-BUDGET-016
    def test_focus_streams_progress_before_the_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            focus, _ = fake_focus(tmp, '{"status": "ready"}')
            engine = Path(focus).parent / 'sublime-loop'
            ack = Path(tmp) / 'progress-seen'
            engine.write_text('#!/usr/bin/env python3\nimport sys,time\nfrom pathlib import Path\n'
                              'if sys.argv[-1] == "status": print(\'{"status": "ready"}\')\n'
                              'else:\n'
                              ' print("test-focus: check still running; elapsed 180s; budget 600s", file=sys.stderr, flush=True)\n'
                              ' for _ in range(200):\n'
                              '  if Path(' + repr(str(ack)) + ').exists(): break\n'
                              '  time.sleep(.01)\n'
                              ' print(\'{"status": "pass"}\')\n')
            process = subprocess.Popen([focus, '--root', '.', 'a.core-test'],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                line = process.stderr.readline()
                self.assertIn('elapsed 180s; budget 600s', line)
                self.assertIsNone(process.poll(), 'progress arrives while the check still waits')
                ack.touch()
                out, err = process.communicate(timeout=5)
                self.assertEqual(0, process.returncode, err)
                self.assertEqual('pass', json.loads(out)['status'])
                self.assertNotIn('check still running', err, 'progress is emitted once')
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()


class RunnerReapTest(Workspace):
    now = 10000
    owned_rss = 24680

    def setUp(self):
        super().setUp()
        (self.run_dir / 'lock').touch()
        (self.run_dir / 'check.lock').touch()
        self.argv_by_pid = {}

    def ps_line(self, argv, pid=4242, started='Sun Nov 29 06:01:02 2026', age='02:30:50'):
        self.argv_by_pid[pid] = argv
        return f"{pid} {started} {age} {self.owned_rss} Sl {' '.join(argv)}\n"

    def java(self, root, *, idle=None):
        markers = [cli.GENERATION_PROP + GEN, cli.ROOT_PROP + str(root)]
        if idle is not None:
            markers.append(cli.IDLE_PROP + str(idle))
        return ['/usr/bin/java', '-Xmx512m', *markers, '-classpath', 'x',
                'clojure.main', '-m', cli.RUNNER_NS]

    def read_argv(self, pid):
        return self.argv_by_pid[pid], []

    def start_ticks(self, pid):
        return 100

    def inventory(self, text, read=None):
        return [cli.runner_disposition(row, self.now) for row in
                cli.runner_rows(text, read or self.read_argv, self.start_ticks)]

    def reap(self, runner, ps, *, yes=True, vanishes=True, exits_on_escalation=False, read=None, start=None):
        signals = []
        elapsed = 0

        def kill(pid, sig):
            signals.append((pid, sig, elapsed))
            if exits_on_escalation and sig == cli.signal.SIGKILL:
                raise ProcessLookupError()

        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds

        def current(pid):
            if signals and (vanishes or signals[-1][1] == cli.signal.SIGKILL):
                return ''
            return ps(pid)

        def target(pid):
            return nullcontext(lambda sig: kill(pid, sig))

        action = cli.reap_runner(runner, yes, current, target, lambda: elapsed, sleep, lambda: self.now,
                                 read=read or self.read_argv, start=start or self.start_ticks)
        return action, signals

    # INTENT-TEST: LOOP-LIST-REAP-024
    def test_reaps_a_runner_whose_root_is_gone(self):
        text = self.ps_line(self.java(self.root / 'gone root'))
        runner, = self.inventory(text)
        self.assertEqual(('orphan-root-gone', '02:30:50', self.owned_rss, str(self.root / 'gone root')),
                         (runner['disposition'], runner['age'], runner['rss_kib'], runner['root']))
        action, signals = self.reap(runner, lambda pid: text)
        self.assertEqual([(4242, cli.signal.SIGTERM, 0)], signals)
        self.assertEqual(('reaped', self.owned_rss), (action['action'], action['rss_freed_kib']))

    # INTENT-TEST: LOOP-LIST-REAP-024
    def test_reaps_a_superseded_generation(self):
        self.write_session(record(self.root, 9090, generation='current'))
        (self.run_dir / 'exit.json').write_text(json.dumps({'generation': GEN, 'idle_s': 600}))
        owner = {'pid': 4360}
        retired = dict(record(self.root, 4242), owner=owner)
        (self.run_dir / 'session.exited.json').write_text(json.dumps(retired))
        text = self.ps_line(self.java(self.root))
        runner, = self.inventory(text)
        self.assertEqual(('orphan-superseded', 600, owner),
                         (runner['disposition'], runner['idle_s'], runner['owner']))
        action, signals = self.reap(runner, lambda pid: text)
        self.assertEqual('reaped', action['action'])
        self.assertEqual([(4242, cli.signal.SIGTERM, 0)], signals)

    # INTENT-TEST: LOOP-LIST-REAP-024
    def test_recent_runner_and_unmarked_java_never_receive_signals(self):
        owner = {'pid': 4321, 'start': 'reported only'}
        session = self.run_dir / 'session.json'
        self.write_session(dict(record(self.root, 4242), owner=owner))
        os.utime(session, (self.now - 5, self.now - 5))
        marked = self.java(self.root, idle=60)
        legacy = ['/usr/bin/java', '-Xmx512m', '-classpath', 'x', 'clojure.main', '-m', cli.RUNNER_NS]
        text = self.ps_line(marked) + self.ps_line(legacy, pid=5050)
        live, unverifiable = self.inventory(text)
        self.assertEqual(('live', 5, owner), (live['disposition'], live['idle_s'], live['owner']))
        self.assertEqual('unverifiable', unverifiable['disposition'])
        for runner in (live, unverifiable):
            _, signals = self.reap(runner, lambda pid: text)
            self.assertEqual([], signals)
        self.assertEqual(self.now - 5, session.stat().st_mtime)

    # INTENT-TEST: LOOP-LIST-REAP-024
    def test_reused_pid_is_never_signalled(self):
        command = self.java(self.root / 'missing')
        runner, = self.inventory(self.ps_line(command))
        replacement = self.ps_line(command, started='Sun Nov 29 09:01:02 2026')
        action, signals = self.reap(runner, lambda pid: replacement)
        self.assertEqual([], signals)
        self.assertEqual(0, action['rss_freed_kib'])

    # INTENT-TEST: LOOP-LIST-REAP-024
    def test_dry_run_sends_no_signals(self):
        text = self.ps_line(self.java(self.root / 'missing'))
        runner, = self.inventory(text)
        action, signals = self.reap(runner, lambda pid: text, yes=False)
        self.assertEqual([], signals)
        self.assertEqual(('would-reap', 0), (action['action'], action['rss_freed_kib']))

    # INTENT-TEST: LOOP-LIST-REAP-024
    def test_term_escalates_only_after_ten_seconds(self):
        text = self.ps_line(self.java(self.root / 'missing'))
        runner, = self.inventory(text)
        action, signals = self.reap(runner, lambda pid: text, vanishes=False)
        self.assertEqual([(4242, cli.signal.SIGTERM, 0), (4242, cli.signal.SIGKILL, 10)], signals)
        self.assertEqual('reaped', action['action'])

    # INTENT-TEST: LOOP-LIST-REAP-024
    def test_a_runner_exiting_during_escalation_is_counted_after_confirmation(self):
        text = self.ps_line(self.java(self.root / 'missing'))
        runner, = self.inventory(text)
        action, signals = self.reap(runner, lambda pid: text, vanishes=False, exits_on_escalation=True)
        self.assertEqual([(4242, cli.signal.SIGTERM, 0), (4242, cli.signal.SIGKILL, 10)], signals)
        self.assertEqual(('reaped', self.owned_rss), (action['action'], action['rss_freed_kib']))

    # INTENT-TEST: LOOP-LIST-REAP-024
    def test_idle_timeout_only_applies_with_the_marker_and_without_an_in_flight_check(self):
        session = self.run_dir / 'session.json'
        self.write_session(record(self.root, 4242))
        os.utime(session, (0, 0))
        for minutes, want in [(None, 'live'), (0, 'live'), (60, 'idle-past-ttl')]:
            text = self.ps_line(self.java(self.root, idle=minutes))
            runner, = self.inventory(text)
            self.assertEqual(want, runner['disposition'])
        (self.run_dir / 'tainted').touch()
        runner, = self.inventory(text)
        self.assertEqual('live', runner['disposition'])

    # INTENT-TEST: LOOP-RECYCLE-METASPACE-048
    def test_ps_shows_metaspace_recycle_setting(self):
        self.write_session(record(self.root, 4242))
        out, err = io.StringIO(), io.StringIO()
        argv = self.java(self.root, idle=0)
        argv.insert(2, '-Ddev.loop.recycle-metaspace-mib=0')
        rows = cli.runner_rows
        with mock.patch.object(cli, 'read_runner_ps', return_value=self.ps_line(argv)), \
                mock.patch.object(cli, 'runner_rows', wraps=lambda text: list(
                    rows(text, self.read_argv, self.start_ticks))), \
                redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(0, cli.main(['ps']))
        self.assertIn('no idle timer, metaspace recycle off', err.getvalue())
        self.assertEqual(0, json.loads(out.getvalue())['runners'][0]['recycle_metaspace_mib'])

    # INTENT-TEST: LOOP-IDLE-RESET-033
    def test_list_names_idle_time_and_remaining_minutes(self):
        self.write_session(record(self.root, 4242))
        session = self.run_dir / 'session.json'
        os.utime(session, (self.now - 71, self.now - 71))
        rows = list(cli.runner_rows(self.ps_line(self.java(self.root, idle=15)),
                                    self.read_argv, self.start_ticks))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, 'read_runner_ps'), mock.patch.object(cli, 'runner_rows', return_value=rows), \
                mock.patch.object(cli.time, 'time', return_value=self.now), \
                redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(0, cli.main(['list']))
        self.assertIn(f'pid=4242 root={self.root} idle for 1 min, stops in 14 min', err.getvalue())
        self.assertEqual(829, json.loads(out.getvalue())['runners'][0]['stops_in_s'])
        self.assertEqual(self.now - 71, session.stat().st_mtime)

        # A runner with no check lock cannot prove its elapsed idle time is safe to reap.
        (self.run_dir / 'check.lock').unlink()
        os.utime(session, (0, 0))
        self.assertEqual('live', cli.runner_disposition(rows[0], self.now)['disposition'])

    # INTENT-TEST: LOOP-IDLE-RESET-033
    def test_inventory_shows_a_long_check_and_keeps_it_out_of_reap(self):
        self.write_session(record(self.root, 4242))
        session = self.run_dir / 'session.json'
        os.utime(session, (0, 0))
        lock = self.run_dir / 'check.lock'
        lock.touch()
        text = self.ps_line(self.java(self.root, idle=15))
        expired, = self.inventory(text)
        self.assertEqual('idle-past-ttl', expired['disposition'])
        child_code = ('import fcntl, sys; f = open(sys.argv[1], "r+"); '
                      'fcntl.lockf(f, fcntl.LOCK_EX); print("locked", flush=True); sys.stdin.read()')
        with subprocess.Popen([sys.executable, '-c', child_code, str(lock)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
            try:
                self.assertEqual('locked', child.stdout.readline().strip())
                row, = self.inventory(text)
                self.assertEqual(('live', True, 0),
                                 (row['disposition'], row['check_in_flight'], row['stops_in_s']))
                action, signals = self.reap(expired, lambda pid: text)
                self.assertEqual(('skipped', []), (action['action'], signals))
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(cli, 'read_runner_ps', return_value=text), \
                        mock.patch.object(cli, 'runner_rows', return_value=list(cli.runner_rows(
                            text, self.read_argv, self.start_ticks))), \
                        redirect_stdout(out), redirect_stderr(err):
                    self.assertEqual(0, cli.main(['list']))
                self.assertIn(f'pid=4242 root={self.root} check in flight', err.getvalue())
                self.assertTrue(json.loads(out.getvalue())['runners'][0]['check_in_flight'])
                self.assertEqual(0, session.stat().st_mtime)
            finally:
                child.stdin.close()

    @contextmanager
    def native_java(self, *app_args):
        java, javac = shutil.which('java'), shutil.which('javac')
        if not (java and javac) or sys.platform not in ('linux', 'darwin'):
            self.skipTest('requires a JDK and Linux or macOS')
        if sys.platform == 'darwin' and (java == '/usr/bin/java' or javac == '/usr/bin/javac'):
            home = subprocess.run(['/usr/libexec/java_home'], capture_output=True, text=True, timeout=10)
            if home.returncode:
                self.skipTest('requires an installed macOS JDK')
            java, javac = (str(Path(home.stdout.strip()) / 'bin' / tool) for tool in ('java', 'javac'))
            if not (os.access(java, os.X_OK) and os.access(javac, os.X_OK)):
                self.skipTest('requires an installed macOS JDK')
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'main.java'
            source.write_text('package clojure; public class main {'
                              'public static void main(String[] args) throws Exception {'
                              'System.out.println("ready"); System.in.read(); }}')
            subprocess.run([javac, '-d', tmp, str(source)], check=True, timeout=30)
            argv = self.java(Path(tmp) / 'missing')
            argv[0] = java
            argv[argv.index('-classpath') + 1] = tmp
            argv.extend(app_args)
            env = dict(os.environ, SUBLIME_ARGV_TEST='a b')
            env.pop('JDK_JAVA_OPTIONS', None)
            env.pop('_JAVA_OPTIONS', None)
            with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env) as child:
                try:
                    self.assertTrue(select.select([child.stdout], [], [], 15)[0], 'Java child did not start')
                    self.assertEqual(b'ready\n', child.stdout.readline())
                    yield child.pid, argv, tmp
                finally:
                    child.stdin.close()
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()

    # INTENT-TEST: LOOP-LIST-REAP-024
    def test_global_list_and_reap_routes_need_no_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            argv = self.java(folder / 'missing root -Dx')
            matching = self.ps_line(argv)
            mismatched = self.ps_line([*argv, 'ps-only argument'], pid=5050)
            warm = shutil.copy2(SCRIPT.with_name('warm-jvm'), folder)
            loop = folder / SCRIPT.name
            loop.write_text(
                '#!/usr/bin/env python3\n'
                'from functools import partial\n'
                'import sys\n'
                f'sys.path.insert(0, {str(Path(__file__).parent)!r})\n'
                'from test_sublime_loop import cli\n'
                f'cli.read_runner_ps = lambda pid=None: {matching + mismatched!r}\n'
                f'cli.runner_rows = partial(cli.runner_rows, read=lambda pid: ({argv!r}, []), start=lambda pid: 100)\n'
                'sys.exit(cli.main())\n'
            )
            loop.chmod(0o755)
            for flag in ('--list', '--reap'):
                result = subprocess.run([warm, flag], cwd=tmp, capture_output=True, text=True, timeout=15)
                self.assertEqual(0, result.returncode, result.stderr + result.stdout)
                receipt = json.loads(result.stdout)
                rows = receipt['runners']
                self.assertEqual('orphan-root-gone', rows[0]['disposition'])
                self.assertEqual(str(folder / 'missing root -Dx'), rows[0]['root'])
                self.assertNotIn('_identity', rows[0])
                if flag == '--reap':
                    self.assertEqual(1, len(rows))
                    self.assertEqual('would-reap', rows[0]['action'])
                else:
                    self.assertEqual(2, len(rows))
                    self.assertEqual('unverifiable', rows[1]['disposition'])
                self.assertFalse((folder / '.dev-loop').exists())

    # INTENT-TEST: LOOP-LIST-REAP-024
    # INTENT-TEST: LOOP-REAP-LAUNCH-SHAPE-032
    def test_non_java_and_ambiguous_markers_are_unverifiable(self):
        java = self.java(self.root / 'missing')
        self.assertEqual([], self.inventory(self.ps_line(['/usr/bin/fake', *java[1:]])))
        repeated_basis = [*java[:4], '-Dclojure.basis=a', '-Dclojure.basis=b', *java[4:]]
        runner, = self.inventory(self.ps_line(repeated_basis))
        self.assertEqual('orphan-root-gone', runner['disposition'])
        ambiguous = [*java[:4], '-classpath', 'duplicate', *java[4:]]
        text = self.ps_line(ambiguous)
        runner, = self.inventory(text)
        self.assertEqual('unverifiable', runner['disposition'])
        _, signals = self.reap(runner, lambda pid: text)
        self.assertEqual([], signals)

    # INTENT-TEST: LOOP-LIST-REAP-024
    def test_matching_session_that_appears_after_listing_is_protected(self):
        text = self.ps_line(self.java(self.root))
        runner, = self.inventory(text)
        self.assertEqual('orphan-superseded', runner['disposition'])
        self.write_session(record(self.root, 4242))
        os.utime(self.run_dir / 'session.json', (self.now, self.now))
        _, signals = self.reap(runner, lambda pid: text)
        self.assertEqual([], signals)

    # INTENT-TEST: LOOP-LIST-REAP-024
    def test_busy_cli_lock_prevents_reaping(self):
        text = self.ps_line(self.java(self.root))
        runner, = self.inventory(text)
        with (self.run_dir / 'lock').open('w') as lock:
            cli.fcntl.flock(lock, cli.fcntl.LOCK_EX)
            action, signals = self.reap(runner, lambda pid: text)
        self.assertEqual(('skipped', []), (action['action'], signals))

    # INTENT-TEST: LOOP-LIST-REAP-024
    # INTENT-TEST: LOOP-REAP-LAUNCH-SHAPE-032
    def test_native_ps_columns_match_runner_parser(self):
        pid = os.getpid()
        metadata = cli.read_runner_ps(pid).strip().split(None, 9)
        self.assertEqual(str(pid), metadata[0])
        # Keep the host's PID, start, age, RSS and state. Substitute only the
        # command so this exercises native ps on Linux and macOS without a JVM.
        root = self.root / 'with spaces'
        launch = cli.runner_command(root, ':test', GEN, idle_minutes=5)
        self.assertIn('["-m" "kaocha-sublime.runner"]', launch[2])
        options = [argument[2:] for argument in launch if argument.startswith('-J')]
        java = ['/usr/bin/java', *options, '-Dclojure.basis=/tmp/deps.basis', '-classpath', 'dependencies',
                'clojure.main', '-m', cli.RUNNER_NS]
        self.argv_by_pid[pid] = java
        runner, = self.inventory(' '.join(metadata[:9]) + ' ' + ' '.join(java))
        self.assertEqual((pid, ' '.join(metadata[1:6]), metadata[6], int(metadata[7])),
                         (runner['pid'], runner['start'], runner['age'], runner['rss_kib']))
        self.assertEqual((str(root), GEN, 5), (runner['root'], runner['generation'], runner['idle_minutes']))

    # INTENT-TEST: LOOP-LIST-REAP-024
    def test_separate_process_record_lock_prevents_reaping(self):
        text = self.ps_line(self.java(self.root))
        runner, = self.inventory(text)
        locker = ('import fcntl, sys\n'
                  'with open(sys.argv[1], "a") as lock:\n'
                  '    fcntl.lockf(lock, fcntl.LOCK_EX)\n'
                  '    print("locked", flush=True)\n'
                  '    sys.stdin.read()\n')
        with subprocess.Popen(['python3', '-c', locker, str(self.run_dir / 'lock')],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
            try:
                self.assertEqual('locked\n', child.stdout.readline())
                listing, = self.inventory(text)
                self.assertEqual('booting', listing['disposition'])
                action, signals = self.reap(runner, lambda pid: text)
                self.assertEqual(('skipped', []), (action['action'], signals))
            finally:
                child.stdin.close()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
        self.assertEqual(0, child.returncode)

    # INTENT-TEST: LOOP-LIST-REAP-024
    def test_existing_root_without_session_and_lock_cannot_prove_an_orphan(self):
        text = self.ps_line(self.java(self.root))
        proposal, = self.inventory(text)
        self.assertEqual('orphan-superseded', proposal['disposition'])
        (self.run_dir / 'lock').unlink()
        runner, = self.inventory(text)
        self.assertEqual('unverifiable', runner['disposition'])
        action, signals = self.reap(proposal, lambda pid: text)
        self.assertEqual(('skipped', []), (action['action'], signals))

    # INTENT-TEST: LOOP-LIST-REAP-024
    def test_global_errors_are_reported_as_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            ps = Path(tmp) / 'ps'
            ps.write_text('#!/bin/sh\nexit 3\n')
            ps.chmod(0o755)
            bad_options = 'list takes no project options and reap takes only --yes'
            cases = [(('list',), 'returned non-zero exit status 3'),
                     (('reap', '--aliases', ':test', '--yes'), bad_options),
                     (('reap', '--idle-minutes', '0', '--yes'), bad_options),
                     (('list', '--idle-minutes=60'), bad_options),
                     (('up', '--yes'), bad_options)]
            for args, error in cases:
                result = subprocess.run([SCRIPT, *args], cwd=tmp,
                                        env=dict(os.environ, PATH=tmp + os.pathsep + os.environ['PATH']),
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(2, result.returncode)
                receipt = json.loads(result.stdout)
                self.assertEqual(('dev-loop.v1', 'unknown'), (receipt['schema'], receipt['status']))
                self.assertIn(error, receipt['error'])
                self.assertNotIn('Traceback', result.stderr)

    # INTENT-TEST: LOOP-LIST-REAP-024
    def test_young_runner_without_session_is_booting(self):
        for age in ('00:35', '08:29', '00:08:29'):
            text = self.ps_line(self.java(self.root), age=age)
            runner, = self.inventory(text)
            self.assertEqual('booting', runner['disposition'])
            _, signals = self.reap(runner, lambda pid: text)
            self.assertEqual([], signals)

    # INTENT-TEST: LOOP-LIST-REAP-024
    def test_old_runner_without_session_is_reapable_when_lock_is_free(self):
        for age in ('08:30', '02:30:50', '1-00:00:00'):
            text = self.ps_line(self.java(self.root), age=age)
            runner, = self.inventory(text)
            self.assertEqual('orphan-superseded', runner['disposition'])
            _, signals = self.reap(runner, lambda pid: text)
            self.assertEqual([(4242, cli.signal.SIGTERM, 0)], signals)

    # INTENT-TEST: LOOP-LIST-REAP-024
    def test_old_runner_without_session_is_booting_while_cli_lock_is_held(self):
        text = self.ps_line(self.java(self.root))
        with (self.run_dir / 'lock').open('w') as lock:
            cli.fcntl.flock(lock, cli.fcntl.LOCK_EX)
            runner, = self.inventory(text)
            self.assertEqual('booting', runner['disposition'])
            _, signals = self.reap(runner, lambda pid: text)
        self.assertEqual([], signals)

    # INTENT-TEST: LOOP-REAP-LAUNCH-SHAPE-032
    def test_verified_java_launch_shapes(self):
        root = self.root / 'missing space -Dx'
        java = self.java(root, idle=5)
        _, heap, generation, root_option, idle, cp, cp_value, *main = java
        golden = [java[0], '-XX:-OmitStackTraceInFastThrow', '-Dfrom.java.opts=a b',
                  '-Dfrom.alias.jvm.opts=yes', heap, generation, root_option, idle,
                  '-Dclojure.basis=/tmp/deps.basis', cp, cp_value, *main]
        cases = [
            golden,
            [*golden, 'with spaces', '', '-Ddev.loop.root=/ignored'],
            [java[0], root_option, '-XX:+UseSerialGC', generation, '-Dclojure.basis=x',
             idle, cp, cp_value, *main],
            [*java[:5], '--add-opens', 'java.base/java.lang=ALL-UNNAMED',
             '--sun-misc-unsafe-memory-access=allow', *java[5:]],
            [*java[:5], '--class-path=x', 'clojure.main', '--main', cli.RUNNER_NS],
            [*java[:6], 'prefix clojure.main -m kaocha-sublime.runner', *main],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                runner, = self.inventory(self.ps_line(argv))
                self.assertEqual(('orphan-root-gone', GEN, str(root), 5),
                                 (runner['disposition'], runner['generation'],
                                  runner['root'], runner['idle_minutes']))

    # INTENT-TEST: LOOP-REAP-LAUNCH-SHAPE-032
    def test_unverifiable_java_launch_shapes(self):
        java = self.java(self.root / 'missing', idle=5)
        refused = [
            ['--module=another.application/main'], ['-m', 'mod/main'], ['--module', 'x'],
            ['-jar', 'app.jar'], ['--source', '21'], ['@args'], ['-cp', '@f'],
            ['--source=21'], ['-d'], ['--describe-module', 'x'],
            ['--add-opens', '--module=other/main'], ['--unknown-option', 'value'],
            ['-cp', 'duplicate'],
        ]
        cases = [([java[0], *options, *java[1:]], []) for options in refused]
        cases.extend([
            (java, ['JDK_JAVA_OPTIONS=--add-opens']),
            (java, ['_JAVA_OPTIONS=-Ddev.loop.root=/actual']),
        ])
        cases.append(([java[0], cli.ROOT_PROP[:-1], *java[1:]], []))
        for marker_index, invalid in [(2, cli.GENERATION_PROP + '-' * 36),
                                      (3, cli.ROOT_PROP + 'relative'),
                                      (4, cli.IDLE_PROP + str(2**63))]:
            cases.extend([([java[0], java[marker_index], *java[1:]], []),
                          ([(invalid if i == marker_index else arg) for i, arg in enumerate(java)], [])])
        cases.append(([java[0], *java[5:], *java[2:5]], []))
        cases.append(([java[0], *java[1:3], '--add-opens', java[3], *java[4:]], []))
        cases.append(([java[0], *java[1:3], '-cp', java[3], *java[-3:]], []))
        for argv, env in cases:
            with self.subTest(argv=argv, env=env):
                read = lambda pid: (argv, env)
                text = self.ps_line(argv)
                runner, = self.inventory(text, read)
                self.assertEqual('unverifiable', runner['disposition'])
                _, signals = self.reap(runner, lambda pid: text, read=read)
                self.assertEqual([], signals)

    # INTENT-TEST: LOOP-REAP-LAUNCH-SHAPE-032
    def test_unreadable_or_unbound_argv_is_never_signalled(self):
        java = self.java(self.root / 'missing')
        text = self.ps_line(java)

        def unreadable(error):
            def read(pid):
                raise error
            return read

        for read in (unreadable(PermissionError('argv')), unreadable(OSError('environment')),
                     lambda pid: ([*java, 'different'], [])):
            with self.subTest(read=read):
                runner, = self.inventory(text, read)
                self.assertEqual('unverifiable', runner['disposition'])
                _, signals = self.reap(runner, lambda pid: text, read=read)
                self.assertEqual([], signals)

    # INTENT-TEST: LOOP-REAP-LAUNCH-SHAPE-032
    def test_java_decoys_are_not_listed(self):
        java = self.java(self.root)
        decoys = [
            [*java[:-1], 'another.app', cli.RUNNER_NS],
            [*java[:-1], cli.RUNNER_NS + '2'],
            ['/bin/bash', '/bin/clojure', '-m', cli.RUNNER_NS],
            [*java[:6], 'clojure.tools.deps.script.make-classpath2', *java[-3:]],
            ['/bin/other', *java[1:]],
            ['', *java[1:]],
            [],
        ]
        text = self.ps_line(java)
        for argv in decoys:
            with self.subTest(argv=argv):
                self.assertEqual([], self.inventory(text, lambda pid: (argv, [])))

        data = struct.pack('=i', len(java)) + b'/bin/bash\0\0' + os.fsencode('\0'.join([*java, '']))
        self.assertEqual([], self.inventory(text, lambda pid: cli.parse_procargs(data)))

    # INTENT-TEST: LOOP-REAP-LAUNCH-SHAPE-032
    def test_incomplete_classpath_option_is_unknown(self):
        self.assertIsNone(cli.launch_shape(['/usr/bin/java', '-cp'], []))

    # INTENT-TEST: LOOP-REAP-LAUNCH-SHAPE-032
    def test_reap_skips_same_pid_after_exec(self):
        java = self.java(self.root / 'missing')
        text = self.ps_line(java)
        runner, = self.inventory(text)
        replacement = self.ps_line([*java, 'different app argument'])
        action, signals = self.reap(runner, lambda pid: replacement)
        self.assertEqual(('skipped', []), (action['action'], signals))

    # INTENT-TEST: LOOP-REAP-LAUNCH-SHAPE-032
    @unittest.skipUnless(sys.platform == 'linux', 'Linux uses exact process start ticks')
    def test_reap_skips_reused_pid_within_the_same_second(self):
        text = self.ps_line(self.java(self.root / 'missing'))
        runner, = self.inventory(text)
        action, signals = self.reap(runner, lambda pid: text, start=lambda pid: 101)
        self.assertEqual(('skipped', []), (action['action'], signals))

    # INTENT-TEST: LOOP-REAP-LAUNCH-SHAPE-032
    def test_native_argv_preserves_argument_boundaries(self):
        with self.native_java('a b', '', '-Dx= y') as (pid, argv, _):
            actual, env = cli.read_argv(pid)
            self.assertEqual(argv, actual)
            self.assertIn('SUBLIME_ARGV_TEST=a b', env)
            with cli.reap_target(pid) as send:
                send(0)

    # INTENT-TEST: LOOP-REAP-LAUNCH-SHAPE-032
    def test_native_reap_confirms_exit_before_parent_collects_child(self):
        @contextmanager
        def target(pid):
            with cli.reap_target(pid) as send:
                def signal_and_wait_for_zombie(sig):
                    send(sig)
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        if cli.read_runner_ps(pid).split(None, 9)[8].startswith('Z'):
                            return
                        time.sleep(.01)
                    self.fail('the child did not exit after the signal')
                yield signal_and_wait_for_zombie

        with self.native_java() as (pid, _, _):
            row, = cli.runner_rows(cli.read_runner_ps(pid))
            runner = cli.runner_disposition(row, time.time())
            result = cli.reap_runner(runner, True, cli.read_runner_ps, target, time.monotonic, time.sleep, time.time)
            self.assertEqual(('reaped', runner['rss_kib']), (result['action'], result['rss_freed_kib']))

    # INTENT-TEST: LOOP-REAP-LAUNCH-SHAPE-032
    def test_macos_procargs_buffer(self):
        data = (struct.pack('=i', 4) + b'/usr/bin/java\0\0\0/usr/bin/java\0a b\0\0-Dx= y\0'
                b'EMPTY=\0OTHER=a=b\0')
        self.assertEqual((['/usr/bin/java', 'a b', '', '-Dx= y'], ['EMPTY=', 'OTHER=a=b']),
                         cli.parse_procargs(data))
        for incomplete in (data[:-2], data.split(b'EMPTY=', 1)[0]):
            with self.subTest(incomplete=incomplete), self.assertRaises(OSError):
                cli.parse_procargs(incomplete)

    # INTENT-TEST: LOOP-REAP-LAUNCH-SHAPE-032
    def test_macos_empty_argv0_cannot_bind(self):
        argv = self.java(self.root / 'missing')
        raw = os.fsencode('\0'.join(['', *argv, 'VAR=value', '']))
        data = struct.pack('=i', len(argv) + 1) + b'/usr/bin/java\0\0' + raw
        text = self.ps_line(['', *argv])
        runner, = self.inventory(text, lambda pid: cli.parse_procargs(data))
        self.assertEqual('unverifiable', runner['disposition'])

    # INTENT-TEST: LOOP-REAP-LAUNCH-SHAPE-032
    def test_macos_truncated_procargs_buffer(self):
        for raw in (b'', b'/usr/bin/java', b'/usr/bin/java\0\0java\0unfinished',
                    b'/usr/bin/java\0\0java\0'):
            with self.subTest(raw=raw), self.assertRaises(OSError):
                cli.parse_procargs(struct.pack('=i', 2) + raw)

    # INTENT-TEST: LOOP-REAP-LAUNCH-SHAPE-032
    def test_reap_read_error_does_not_confirm_exit(self):
        text = self.ps_line(self.java(self.root / 'missing'))
        runner, = self.inventory(text)

        def read(pid):
            if signalled and source == 'argv':
                raise error
            return self.read_argv(pid)

        def ps(pid):
            if signalled and source == 'ps':
                raise error
            return text

        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds

        def target(pid):
            return nullcontext(signalled.append)

        cases = [
            ('argv', PermissionError('cannot read argv'), ('unconfirmed', 0)),
            ('argv', FileNotFoundError('cannot read proc entry'), ('unconfirmed', 0)),
            ('ps', subprocess.CalledProcessError(3, 'ps'), ('unconfirmed', 0)),
            ('argv', ProcessLookupError(), ('reaped', self.owned_rss)),
        ]
        for source, error, expected in cases:
            with self.subTest(source=source, error=error):
                signalled = []
                elapsed = 0
                action = cli.reap_runner(runner, True, ps, target, lambda: elapsed, sleep,
                                         lambda: self.now, read=read, start=self.start_ticks)
                self.assertEqual([cli.signal.SIGTERM], signalled)
                self.assertEqual(expected, (action['action'], action['rss_freed_kib']))
