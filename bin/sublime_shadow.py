"""Detached, non-authoritative comparisons of focused JVM and Babashka checks."""
from contextlib import suppress
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from sublime_bb import CensusError, check_command, ensure_census, jvm_only_flag, run_check
from sublime_stats import append_check, jvm_row

# INTENT: LOOP-BB-SHADOW-044
HARD_LIMIT = 120
RESULT_LIMIT = 115


def cache_path(root):
    cache = root / '.dev-loop/bb'
    if cache.is_symlink():
        raise CensusError('cache-path', 'The bb cache must be separate from JVM receipts')
    cache.mkdir(parents=True, exist_ok=True)
    return cache


def supervise(command, output, budget):
    process = subprocess.Popen(command, start_new_session=True, stdin=subprocess.DEVNULL,
                               stdout=output, stderr=subprocess.STDOUT)
    try:
        return process.wait(timeout=budget)
    except subprocess.TimeoutExpired:
        return None
    finally:
        # Keep the group leader unreaped if it times out. Also clean up any ordinary
        # descendants still holding the dedicated log open after an early exit.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def launch(loop, job, argv):
    root, receipt_path = json.loads(job)
    os.setsid()
    os.nice(10)
    with (cache_path(Path(root)) / 'shadow.log').open('ab', buffering=0) as output:
        code = supervise([loop, '--jvm-receipt', receipt_path, *argv, '--root', root], output, HARD_LIMIT)
        if code != 0:
            detail = 'process group exceeded 120 seconds' if code is None else f'exited {code}'
            output.write(f'bb-shadow: {detail}\n'.encode())


def dropped_names(cache, env_key):
    dropped = set()
    with suppress(FileNotFoundError), (cache / 'dropped.jsonl').open() as log:
        for line in log:
            with suppress(ValueError, TypeError, KeyError):
                event = json.loads(line)
                if event['env_key'] == env_key:
                    dropped.add(event['ns'])
    return dropped


def drop(cache, names, env_key, reason):
    at = datetime.now(timezone.utc).isoformat()
    with (cache / 'dropped.jsonl').open('ab', buffering=0) as log:
        for ns in sorted(names):
            log.write((json.dumps(dict(ns=ns, reason=reason, at=at, env_key=env_key))
                       + '\n').encode())


def outcome(receipt):
    counts = receipt.get('counts')
    if not isinstance(counts, dict):
        counts = {}
    parts = [counts.get(key) for key in ('pass', 'fail', 'error')]
    assertions = sum(parts) if all(type(part) is int for part in parts) else counts.get('assertions')
    verdict = receipt.get('status')
    if verdict not in ('pass', 'fail') or counts.get('error'):
        verdict = 'error'
    return dict(verdict=verdict, assertions=assertions, counts=counts, wall_s=receipt.get('wall_s'),
                **{key: receipt[key] for key in ('stage', 'cause') if key in receipt})


def has_test_evidence(receipt, result):
    tests, assertions = result['counts'].get('tests'), result['assertions']
    return (receipt.get('status') in ('pass', 'fail') and type(tests) is int and tests > 0
            and type(assertions) is int and assertions >= 0)


def membership(receipt):
    tests = receipt.get('tests')
    if tests is None:
        timings = receipt.get('test-timings', receipt.get('slowest'))
        count = (receipt.get('counts') or {}).get('tests')
        if isinstance(timings, list) and len(timings) == count:
            tests = [entry.get('test') if isinstance(entry, dict) else None for entry in timings]
    if isinstance(tests, list) and all(isinstance(test, str) for test in tests):
        return set(tests)
    return None


# INTENT: LOOP-BB-PARITY-046
def per_test(receipt, result, ns):
    rows = receipt.get('test-evidence')
    if receipt.get('test-evidence-complete') is not True or not isinstance(rows, list):
        return None
    tests = {}
    for row in rows:
        if not isinstance(row, dict):
            return None
        test, verdict, assertions = (row.get(field) for field in ('test', 'verdict', 'assertions'))
        if (not isinstance(test, str) or not test.startswith(ns + '/') or test == ns + '/'
                or verdict not in ('pass', 'fail', 'error') or type(assertions) is not int
                or assertions < 0 or test in tests):
            return None
        tests[test] = dict(membership=True, verdict=verdict, assertions=assertions)
    if (len(tests) != result['counts']['tests']
            or sum(row['assertions'] for row in tests.values()) != result['assertions']):
        return None
    return tests


def compare_receipts(jvm, bb, *, ns=None):
    jvm_result, bb_result = outcome(jvm), outcome(bb)
    pair = dict(jvm=jvm_result, bb=bb_result, agree=None, skip_reason='incomplete-evidence')
    if not (has_test_evidence(jvm, jvm_result) and has_test_evidence(bb, bb_result)):
        return pair
    if ns is not None:
        jvm_rows, bb_rows = per_test(jvm, jvm_result, ns), per_test(bb, bb_result, ns)
        if jvm_rows is None or bb_rows is None:
            return pair
        differed = []
        for test in sorted(jvm_rows.keys() | bb_rows.keys()):
            left = bb_rows.get(test, dict(membership=False))
            right = jvm_rows.get(test, dict(membership=False))
            fields = ('verdict', 'assertions') if left['membership'] and right['membership'] else ('membership',)
            differed.extend(dict(ns=ns, test=test, field=field, bb=left[field], jvm=right[field])
                            for field in fields if left[field] != right[field])
        pair.update(agree=not differed, skip_reason=None, differed=differed)
    else:
        jvm_tests, bb_tests = membership(jvm), membership(bb)
        pair.update(skip_reason=None,
                    agree=(jvm_result['verdict'] == bb_result['verdict']
                           and jvm_result['assertions'] == bb_result['assertions']
                           and jvm_result['counts']['tests'] == bb_result['counts']['tests']
                           and (jvm_tests is None or bb_tests is None or jvm_tests == bb_tests)))
    return pair


def compare(args, resolve_root, default_aliases, valid_target):
    started = time.monotonic()
    root = resolve_root(args.root, Path.cwd())
    if not args.jvm_receipt:
        raise CensusError('usage', 'bb-shadow requires --jvm-receipt')
    jvm = json.loads(Path(args.jvm_receipt).read_text())
    if (jvm.get('root') != str(root) or jvm.get('authority') is False
            or jvm.get('status') not in ('pass', 'fail', 'unknown', 'unverified')):
        raise CensusError('jvm-receipt', 'bb-shadow requires a JVM check receipt for this root')
    names = [name for arg in args.names for name in arg.split(',') if name]
    namespaces = {name.partition('/')[0] for name in names}
    row = jvm_row(jvm, names, None, None, None)
    row.update(runtime='shadow', jvm=outcome(jvm), bb=None, agree=None, skip_reason=None)
    attempted = False
    try:
        if flag := jvm_only_flag(args):
            raise CensusError('jvm-only:' + flag, flag)
        if not names or not all(map(valid_target, names)):
            raise CensusError('invalid-targets', 'Expected namespace or namespace/var targets')
        if isinstance(jvm.get('checks'), list) and set(jvm['checks']) != set(names):
            raise CensusError('jvm-selection', 'The JVM receipt is for a different selection')
        cache = cache_path(root)
        aliases = default_aliases(root) if args.aliases is None else args.aliases
        # The launcher owns this session; direct invocations give Babashka its own group.
        new_session = os.getsid(0) != os.getpid()
        ensure_census(root, cache, aliases, new_session=new_session)
        command, version, env_key = check_command(root, cache, aliases, names, require_pin=True)
        row.update(bb_version=version, env_key=env_key)
        if namespaces & dropped_names(cache, env_key):
            raise CensusError('dropped', 'Selection includes a namespace dropped in this environment')
        attempted = True
        remaining = RESULT_LIMIT - (time.monotonic() - started)
        budget = min(args.timeout or RESULT_LIMIT, remaining)
        bb = run_check(command, root, names, budget, sys.stdout, new_session=new_session)
    except (CensusError, OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        reason = getattr(exc, 'cause', 'bb-shadow')
        print(f'bb-shadow: {reason}: {exc}', file=sys.stderr)
        if not attempted:
            row['skip_reason'] = reason
            append_check(row)
            return 0
        bb = dict(status='unknown', cause=reason)
    bb['wall_s'] = round(time.monotonic() - started, 4)
    row.update(compare_receipts(jvm, bb))
    if row['agree'] is None:
        print('bb-shadow: incomplete test evidence', file=sys.stderr)
    cause = bb.get('cause')
    if row['agree'] is False or cause in ('timeout', 'crash'):
        reason = 'shadow-disagree' if row['agree'] is False else 'shadow-' + cause
        print(f'bb-shadow: {reason} for ' + ', '.join(sorted(namespaces)), file=sys.stderr)
        try:
            drop(cache, namespaces, env_key, reason)
        except OSError as exc:
            print(f'bb-shadow: could not record drop: {exc}', file=sys.stderr)
    append_check(row)
    return 0


if __name__ == '__main__':
    launch(sys.argv[1], sys.argv[2], sys.argv[3:])
