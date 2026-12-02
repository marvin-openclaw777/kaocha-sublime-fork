import pathlib
import shutil
import subprocess
import unittest


class RatchetSelftest(unittest.TestCase):
    # INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
    @unittest.skipUnless(shutil.which("bb"), "bb is absent; ratchet-selftest requires Babashka")
    def test_bb_ratchet_selftest(self):
        root = pathlib.Path(__file__).resolve().parents[1]
        result = subprocess.run(
            ["bb", "ratchet-selftest"], cwd=root, capture_output=True, text=True
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("PASS", result.stdout)
