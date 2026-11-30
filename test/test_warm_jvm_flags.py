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
