"""Verify effective HotSpot flags through the real warm JVM launcher."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

BIN = Path(__file__).resolve().parents[1] / 'bin'
REQUIRED_TOOLS = ('clojure', 'clj-nrepl-eval', 'jcmd')


# INTENT-TEST: LOOP-BB-LAZY-047
class WarmJvmAutoTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.directory / 'project with spaces'
        self.root.mkdir()
        (self.root / 'deps.edn').write_text('{}')
        self.marker = self.root / '.bb-first'
        self.calls = self.directory / 'calls'
        self.warm = Path(shutil.copy2(BIN / 'warm-jvm', self.directory))
        loop = self.directory / 'sublime-loop'
        loop.write_text("""#!/bin/sh
printf '%s\\n' "$@" > "$CALLS"
printf 'ready\\n'
printf 'boot diagnostic\\n' >&2
exit 0
""")
        loop.chmod(0o755)

    def run_warm(self, *args, cwd=None):
        return subprocess.run([self.warm, *args], cwd=cwd or self.directory,
                              env=dict(os.environ, CALLS=str(self.calls)),
                              text=True, capture_output=True, timeout=10)

    def test_auto_warm_jvm_defers(self):
        self.marker.write_text(' \tauto\n\n')
        alias = self.directory / 'unresolved-link'
        alias.symlink_to(self.root, target_is_directory=True)
        result = self.run_warm('--aliases', ':test', '--root', alias, '--idle-minutes', '3')
        self.assertEqual((0, ''), (result.returncode, result.stderr))
        self.assertEqual(f'warm-jvm: bb-first auto in {self.root}: the warm JVM starts at '
                         'the first check that needs it (warm-jvm --force to start it now)\n',
                         result.stdout)
        self.assertFalse(self.calls.exists())

    def test_auto_warm_jvm_force(self):
        self.marker.write_text('auto\n')
        result = self.run_warm('--root', self.root, '--force', '--idle-minutes', '5')
        self.assertEqual((0, 'ready\n', 'boot diagnostic\n'),
                         (result.returncode, result.stdout, result.stderr))
        self.assertEqual(['--root', str(self.root), '--idle-minutes', '5', 'up'],
                         self.calls.read_text().splitlines())

    def test_non_auto_warm_jvm_unchanged(self):
        for marker in (None, 'shadow\n', 'auto\nother\n'):
            with self.subTest(marker=marker):
                if marker is not None:
                    self.marker.write_text(marker)
                args = ['--root', self.root.name, '--aliases', ':test', '--env', 'LABEL=two words']
                result = self.run_warm(*args)
                self.assertEqual((0, 'ready\n', 'boot diagnostic\n'),
                                 (result.returncode, result.stdout, result.stderr))
                self.assertEqual([*args, 'up'], self.calls.read_text().splitlines())


# Boots three real JVMs, so it never runs by default: the plain Python gate stays JVM-free on a
# developer machine. Set KAOCHA_SUBLIME_NATIVE_CLOJURE=1 (Anvil) to run it.
@unittest.skipUnless(os.environ.get('KAOCHA_SUBLIME_NATIVE_CLOJURE') == '1'
                     and all(map(shutil.which, REQUIRED_TOOLS)),
                     'set KAOCHA_SUBLIME_NATIVE_CLOJURE=1; requires Clojure CLI, clj-nrepl-eval, and jcmd')
class WarmJvmFlagsTest(unittest.TestCase):
    # INTENT-TEST: LOOP-SOFTREF-038
    def test_soft_reference_default_and_overrides(self):
        env = os.environ.copy()
        for name in ('JAVA_OPTS', 'JAVA_TOOL_OPTIONS', 'JDK_JAVA_OPTIONS', '_JAVA_OPTIONS'):
            env.pop(name, None)
        flag = '-XX:SoftRefLRUPolicyMSPerMB='
        cases = (
            ('default', '{}', (), 0),
            ('project alias', '{:aliases {:test {:jvm-opts ["' + flag + '1000"]}}}', (), 1000),
            ('JAVA_OPTS', '{}', ('--env', 'JAVA_OPTS=' + flag + '1000'), 1000),
        )
        for label, deps, opts, expected in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                (root / 'deps.edn').write_text(deps)
                root_args = ['--root', str(root)]
                try:
                    up = subprocess.run([BIN / 'warm-jvm', *root_args, *opts], env=env,
                                        capture_output=True, text=True, timeout=480)
                    self.assertEqual(0, up.returncode, up.stdout + up.stderr)
                    session = json.loads(up.stdout)
                    self.assertEqual('ready', session['status'], session)
                    flags = subprocess.check_output(['jcmd', str(session['pid']), 'VM.flags'],
                                                    env=env, text=True, timeout=30)
                    self.assertIn(flag + str(expected), flags.split(), flags)
                finally:
                    if (root / '.dev-loop/session.json').is_file():
                        down = subprocess.run([BIN / 'sublime-loop', *root_args, 'down'], env=env,
                                              capture_output=True, text=True, timeout=30)
                        self.assertEqual(0, down.returncode, down.stdout + down.stderr)
