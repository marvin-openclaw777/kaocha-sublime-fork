"""Exercise wrapper dispatch without starting a JVM or Babashka."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

BIN = Path(__file__).resolve().parents[1] / "bin"


class WrapperSymlinksTest(unittest.TestCase):
    # INTENT-TEST: LOOP-WRAPPER-SYMLINKS-055
    def test_symlinked_wrappers_find_their_installation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            repo = root / "repo with spaces"
            installed = repo / "bin"
            installed.mkdir(parents=True)
            shims = root / "shims"
            shims.mkdir()
            for stub in (installed / "sublime-loop", shims / "bb"):
                stub.write_text(r"""#!/bin/sh
printf '%s\n' "$@"
""")
                stub.chmod(0o755)
            absolute = root / "absolute"
            relative = root / "relative"
            chain = root / "chain"
            for link_dir in (absolute, relative, chain):
                link_dir.mkdir()

            cases = (
                ("test-focus", ("--runtime", "bb", "sample-test"),
                 ("--runtime", "bb", "bb-check", "sample-test")),
                ("warm-jvm", ("--root", ".", "--force"), ("--root", ".", "up")),
                *(
                    (f"kaocha-{command}", ("--help",),
                     ("--config", str(repo / "bb.edn"), "--classpath", str(repo / "src"),
                      "-m", f"kaocha-sublime.{command}", "--help"))
                    for command in ("reap", "status")
                ),
            )
            env = dict(os.environ, PATH=f"{shims}{os.pathsep}{os.environ['PATH']}")
            for name, args, expected in cases:
                wrapper = Path(shutil.copy2(BIN / name, installed))
                (absolute / name).symlink_to(wrapper)
                (relative / name).symlink_to(os.path.relpath(wrapper, relative))
                (chain / name).symlink_to(os.path.relpath(relative / name, chain))
                for link_dir in (installed, absolute, relative, chain):
                    with self.subTest(wrapper=name, link=link_dir.name):
                        result = subprocess.run(
                            [link_dir / name, *args], cwd=root, env=env,
                            text=True, capture_output=True, timeout=10,
                        )
                        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
                        self.assertEqual(list(expected), result.stdout.splitlines())
