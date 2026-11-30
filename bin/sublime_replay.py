"""Replay focused-check history against one project's warm test loop."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

import sublime_bb
import sublime_stats


# INTENT: LOOP-BB-REPLAY-045
ROUTE_ERRORS = (sublime_bb.CensusError, OSError, ValueError, RuntimeError, KeyError, TypeError)


def select_lines(path, root, top, all_lines, limit, valid_target):
    project_paths = {root, top}
    basenames = {path.name for path in project_paths}
    totals = dict(kept=0, skipped=0, unattributed=0, stale=0, limited=0)
    selected = []
    with path.open(encoding='utf-8') as history:
        if history.readline().rstrip('\n') != 'timestamp\tcwd\tnamespaces':
            raise ValueError('expected a TSV header with timestamp, cwd and namespaces')
        for number, line in enumerate(history, 2):
            fields = line.rstrip('\n').split('\t')
            if len(fields) != 3:
                raise ValueError(f'line {number}: expected three TSV fields')
            _, cwd, targets = fields
            if not cwd:
                totals['unattributed'] += 1
            if not all_lines:
                matches = cwd and (Path(cwd).name in basenames
                                   or Path(os.path.realpath(os.path.expanduser(cwd))) in project_paths)
                if not matches:
                    totals['skipped'] += bool(cwd)
                    continue
            if limit is not None and len(selected) >= limit:
                totals['limited'] += 1
                continue
            names = targets.split()
            if not names or not all(map(valid_target, names)):
                raise ValueError(f'line {number}: expected namespace or namespace/var targets')
            selected.append(names)
    totals['kept'] = len(selected)
    return selected, totals


def prepare_catalog(root, aliases, cache):
    if cache.is_symlink():
        raise sublime_bb.CensusError('cache-path', 'The bb cache must be separate from JVM receipts')
    sublime_bb.census(root, aliases, argparse.Namespace(refresh=False, classpath_file=None))
    return {row['ns'] for row in json.loads((cache / 'census.json').read_text())['namespaces']}


def jvm_command(script, root, aliases, focus, command, *args):
    # Use the existing focus bookkeeping so the replay row is the only stats row.
    done = subprocess.run([str(script), '--root', str(root), '--aliases', aliases, command, *args],
                          cwd=root, env=dict(os.environ, KAOCHA_SUBLIME_FOCUS_FILE=str(focus),
                                             KAOCHA_SUBLIME_REPLAY_CHECK='1'),
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, errors='replace')
    try:
        receipt = json.loads(done.stdout)
        if isinstance(receipt, dict) and isinstance(receipt.get('status'), str):
            return receipt
    except ValueError:
        pass
    return dict(status='unknown', cause='no-receipt',
                error=f'JVM {command} produced no valid receipt (exit {done.returncode})')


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


def membership(receipt):
    tests = receipt.get('tests')
    if tests is None:
        timings = receipt.get('test-timings', receipt.get('slowest'))
        if isinstance(timings, list) and len(timings) == (receipt.get('counts') or {}).get('tests'):
            tests = [entry.get('test') if isinstance(entry, dict) else None for entry in timings]
    if isinstance(tests, list) and all(isinstance(test, str) for test in tests):
        return set(tests)
    return None


def complete(receipt, result):
    tests = result['counts'].get('tests')
    assertions = result['assertions']
    return (receipt.get('status') in ('pass', 'fail') and type(tests) is int and tests > 0
            and type(assertions) is int and assertions >= 0)


def comparison(jvm, bb):
    jvm_out, bb_out = outcome(jvm), outcome(bb)
    pair = dict(jvm=jvm_out, bb=bb_out, agree=None, skip_reason='incomplete-evidence')
    if complete(jvm, jvm_out) and complete(bb, bb_out):
        jvm_tests, bb_tests = membership(jvm), membership(bb)
        pair.update(skip_reason=None,
                    agree=(all(jvm_out[key] == bb_out[key] for key in ('verdict', 'assertions'))
                           and (jvm_tests is None or bb_tests is None or jvm_tests == bb_tests)))
    return pair


def last_jvm_step(focus):
    if focus.is_file() and (lines := focus.read_text().splitlines()):
        return json.loads(lines[-1])
    return {}


def run_bb(route, root, names):
    command, version, env_key = route
    started = time.monotonic()
    try:
        bb = sublime_bb.run_check(command, root, names, 30, subprocess.DEVNULL)
    except ROUTE_ERRORS as exc:
        bb = dict(status='unknown', cause=getattr(exc, 'cause', 'bb-check'))
        print(f'replay: babashka check failed for {" ".join(names)}: {exc}', file=sys.stderr)
    bb['wall_s'] = round(time.monotonic() - started, 4)
    return bb, version, env_key


def replay_lines(args, script, root, aliases, selected, totals, replay_id):
    cache = root / '.dev-loop/bb'
    results = Counter()
    with tempfile.TemporaryDirectory() as directory:
        focus = Path(directory) / 'focus.jsonl'
        started = False
        if not args.dry_run:
            status = jvm_command(script, root, aliases, focus, 'status')
            if status['status'] != 'ready' and not args.yes_start_jvm:
                raise RuntimeError('no ready warm JVM for this root; use --yes-start-jvm to allow startup')
        catalog = None
        catalog_error = None
        pin = None
        try:
            catalog = prepare_catalog(root, aliases, cache)
            pin_file = root / '.bb-version'
            if pin_file.is_file():
                pin = pin_file.read_text().strip()
        except ROUTE_ERRORS as exc:
            catalog_error = f'{getattr(exc, "cause", "census")}: {exc}'
            print(f'replay: {catalog_error}', file=sys.stderr)
            if catalog is None:
                totals['stale'] = 'unknown'
        if not args.dry_run and status['status'] == 'ready' and status.get('aliases', aliases) != aliases:
            raise RuntimeError(f"warm JVM uses {status['aliases']}; replay requested {aliases}")
        if not args.dry_run and status['status'] != 'ready':
            boot = jvm_command(script, root, aliases, focus, 'up')
            if boot['status'] != 'ready':
                raise RuntimeError(boot.get('error_detail') or boot.get('error') or 'JVM failed to start')
            started = last_jvm_step(focus).get('started', False)
        for names in selected:
            route, reason = None, catalog_error
            missing = sorted({name.partition('/')[0] for name in names} - catalog) if catalog is not None else []
            if missing:
                totals['stale'] += 1
                reason = 'stale-namespace: ' + ', '.join(missing)
            elif reason is None:
                try:
                    candidate = sublime_bb.check_command(root, cache, aliases, names)
                    if pin is not None and candidate[1] != pin:
                        raise sublime_bb.CensusError('pin-mismatch', f'.bb-version requires {pin}; found {candidate[1]}')
                    route, reason = candidate, 'candidate'
                except ROUTE_ERRORS as exc:
                    reason = ' '.join(str(exc).split())
            if args.dry_run:
                results['eligible'] += route is not None
                continue
            focus.unlink(missing_ok=True)
            receipt = jvm_command(script, root, aliases, focus, 'check', *names)
            receipt.setdefault('root', str(root))
            step = last_jvm_step(focus)
            row = sublime_stats.jvm_row(receipt, names, not started and step.get('running') is True,
                                        started, step.get('env_key'))
            started = False
            row.update(replay=True, replay_id=replay_id, replay_eligible=False, route_reason=reason)
            if route is not None:
                bb, version, env_key = run_bb(route, root, names)
                row.update(runtime='shadow', bb_version=version, env_key=env_key, **comparison(receipt, bb))
                row['replay_eligible'] = row['agree'] is not None
                if row['replay_eligible']:
                    results['eligible'] += 1
                    results['agree' if row['agree'] else 'disagree'] += 1
                else:
                    results['incomplete'] += 1
            sublime_stats.append_check(row)
    return results


def limit_value(value):
    if not value.isdecimal():
        raise argparse.ArgumentTypeError('expected a nonnegative integer')
    return int(value)


def replay_command(argv, script, resolve_root, git_toplevel, default_aliases, valid_target):
    parser = argparse.ArgumentParser(prog='sublime-loop replay')
    parser.add_argument('--root', required=True)
    parser.add_argument('--from', dest='history', type=Path, required=True)
    parser.add_argument('--aliases')
    parser.add_argument('--all-lines', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--limit', type=limit_value)
    parser.add_argument('--yes-start-jvm', action='store_true')
    args = parser.parse_args(argv)
    replay_id = uuid.uuid4().hex
    try:
        root = resolve_root(args.root, Path.cwd())
        top = git_toplevel(root) or root
        aliases = default_aliases(root) if args.aliases is None else args.aliases
        if not re.fullmatch(r'(:[A-Za-z0-9_.*+!?<>=/-]+)+', aliases):
            raise ValueError('--aliases must look like :test:dev')
        selected, totals = select_lines(args.history, root, top, args.all_lines, args.limit, valid_target)
        results = replay_lines(args, script, root, aliases, selected, totals, replay_id) if selected else Counter()
        print('Lines kept: {kept}, skipped (other repo): {skipped}, unattributed: {unattributed}, '
              'stale: {stale}, limited: {limited}'.format(**totals))
        print('BB eligible: {eligible}, agree: {agree}, disagree: {disagree}, '
              'incomplete: {incomplete}'.format_map(results))
        if not args.dry_run:
            checks = sublime_stats.read_checks(root, None, datetime.now(timezone.utc), replay_id=replay_id)
            sublime_stats.print_report(sublime_stats.report_checks(checks))
    except (OSError, ValueError, RuntimeError) as exc:
        print(f'replay: {exc}', file=sys.stderr)
        return 2
    return 0
