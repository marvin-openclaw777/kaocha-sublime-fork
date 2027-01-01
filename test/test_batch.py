import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from stats_test_support import isolate_stats as setUpModule

BIN = Path(__file__).resolve().parents[1] / 'bin'


# INTENT-TEST: LOOP-BATCH-067
class BatchTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.batch = runpy.run_path(str(BIN / 'sublime_batch.py'))

    def test_schedule(self):
        history = self.root / 'times'
        jobs = ['a', 'b', 'c']
        for contents in ('bad', '[]', '{}'):
            history.write_text(contents)
            self.assertEqual(jobs, self.batch['schedule'](jobs, history))
        history.write_text('{"b":50,"a":1,"d":9000}')
        self.assertEqual(['b', 'a', 'c'], self.batch['schedule'](jobs, history))

    def test_results(self):
        results = self.batch['results']
        good = dict(target='a', status='pass', counts=dict(tests=1, assertions=1, fail=0, error=0), ms=50)
        self.assertEqual('unknown', results(self.root, ['a'], [0])['status'])
        for change, codes, expected in [({}, [0, 0], 'pass'), ({}, [0, 1], 'unknown'),
                                        ({'status': 'fail'}, [0], 'fail'),
                                        ({'target': 'b'}, [0], 'unknown'),
                                        ({'counts': dict(tests=1, assertions=0, fail=0, error=0)}, [0], 'unknown'),
                                        ({'counts': {}}, [0], 'unknown')]:
            (self.root / '0.json').write_text(json.dumps({**good, **change}))
            self.assertEqual(expected, results(self.root, ['a'], codes)['status'])

    # INTENT-TEST: LOOP-SLOTS-068
    def test_worker_slots(self):
        slots = self.batch['slots']
        with slots(self.root, 2, 3) as first:
            self.assertEqual(2, len(first))
            with slots(self.root, 2, 3) as second:
                self.assertEqual(1, len(second))
                with slots(self.root, 1, 3) as third:
                    self.assertEqual(0, len(third))
        with slots(self.root, 3, 3) as available:
            self.assertEqual(3, len(available))

    @unittest.skipUnless(os.getenv('KAOCHA_SUBLIME_NATIVE_CLOJURE') == '1', 'requires JVMs')
    def test_native_batch(self):
        (self.root / 'deps.edn').write_text('{:aliases {:test {:extra-paths ["test"]}}}')
        (self.root / 'test').mkdir()
        for name, body in [('a', 'true'), ('b', '(do (doto (Thread. (fn [] (is false))) .start .join) true)'), ('c', 'true')]:
            (self.root / 'test' / (name + '_test.clj')).write_text(
                f'(ns {name}-test (:require [clojure.test :refer [is deftest]])) (deftest x (is {body}))')
        for jobs, code in [(['a-test', 'b-test', 'c-test'], 1), (['c-test', 'a-test'], 0)]:
            p = subprocess.run([BIN / 'test-batch', '--workers', '2', *jobs], cwd=self.root,
                               capture_output=True, text=True, timeout=120)
            if p.returncode != code:
                logs = [f.read_text()[-2000:] for f in self.root.glob('.dev-loop/batches/*/*/log')]
                self.fail((p.returncode, p.stderr, p.stdout, logs))
            self.assertCountEqual(jobs, [r['target'] for r in json.loads(p.stdout)['results']])

    # INTENT-TEST: LOOP-CANCEL-071
    def test_batch_cancellation(self):
        import fcntl
        import signal
        import sys
        import time

        (self.root / 'deps.edn').write_text('{}')
        fake = self.root / 'clojure'
        fake.write_text(f'''#!{sys.executable}
import fcntl, os, signal
signal.alarm(20)
with open("alive", "w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    print(os.getpid(), file=lock, flush=True)
    signal.pause()
''')
        fake.chmod(0o755)
        env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ['PATH'],
                   KAOCHA_SUBLIME_STATE_DIR=str(self.root))
        marker = self.root / 'alive'
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGKILL):
            with self.subTest(signal=sig):
                marker.unlink(missing_ok=True)
                parent = subprocess.Popen([BIN / 'test-batch', '--shared-workers', '1', 'a-test'],
                                          cwd=self.root, env=env, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL)
                try:
                    deadline = time.monotonic() + 5
                    while not (marker.exists() and marker.read_text().strip()):
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(.01)
                    parent.send_signal(sig)
                    self.assertNotEqual(0, parent.wait(timeout=5))
                    with marker.open() as lock:
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            alive = False
                        except BlockingIOError:
                            alive = True
                        try:
                            if sig != signal.SIGKILL:
                                self.assertFalse(alive)
                            with self.batch['slots'](self.root / 'slots', 1, 1) as free:
                                self.assertEqual(not alive, bool(free))
                        finally:
                            if alive:
                                os.kill(int(marker.read_text()), signal.SIGKILL)
                                fcntl.flock(lock, fcntl.LOCK_EX)
                finally:
                    if parent.poll() is None:
                        parent.kill()
                        parent.wait()
