"""Temporary per-module state for focused-check tests and their subprocesses."""
import os
import tempfile
import unittest


def isolate_stats():
    state = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(state.cleanup)
    previous = os.environ.get('KAOCHA_SUBLIME_STATE_DIR')
    os.environ['KAOCHA_SUBLIME_STATE_DIR'] = state.name

    def restore():
        if previous is None:
            os.environ.pop('KAOCHA_SUBLIME_STATE_DIR', None)
        else:
            os.environ['KAOCHA_SUBLIME_STATE_DIR'] = previous

    unittest.addModuleCleanup(restore)
