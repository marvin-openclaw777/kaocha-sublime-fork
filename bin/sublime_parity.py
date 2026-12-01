"""Verify Babashka against the normal focused JVM check before opting in."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time

import sublime_bb as bb
from sublime_replay import jvm_command
from sublime_shadow import cache_path, compare_receipts, drop, dropped_names

# INTENT: LOOP-BB-PARITY-046
EVIDENCE_ERRORS = (bb.CensusError, OSError, ValueError, RuntimeError, KeyError, TypeError)


def environment(root, aliases):
    deps = (root / 'deps.edn').read_bytes()
    binary, version = bb.pinned_bb(root, cache_path(root), require_pin=True)
    classpath = bb.read_classpath(root, aliases, None)
    if deps != (root / 'deps.edn').read_bytes():
        raise RuntimeError('deps.edn changed while resolving the classpath')
    return binary, version, classpath, bb.environment_key(root, deps, aliases, version, classpath)


def opt_in(root, aliases, mode):
    _, version, _, key = environment(root, aliases)
    bb.verified_namespaces(root, cache_path(root), key, version)
    bb.write_atomic(root / '.bb-first', mode + '\n')


def catalog(root, aliases, cache, key, pinned):
    bb.census(root, aliases, argparse.Namespace(refresh=False, classpath_file=None), pinned=pinned)
    data = json.loads((cache / 'census.json').read_text())
    if data['env_key'] != key or not data['bb_pinned']:
        raise RuntimeError('Babashka environment changed during parity')
    return data


def namespace_evidence(script, root, aliases, command, ns):
    try:
        babashka = bb.run_check(command, root, [ns], 900, subprocess.DEVNULL)
    except EVIDENCE_ERRORS as exc:
        babashka = {'status': 'unknown', 'error': str(exc)}
    try:
        jvm = jvm_command(script, root, aliases, None, 'check', '--test-evidence', ns)
        if jvm.get('checks') != [ns] or jvm.get('root') != str(root):
            jvm = {'status': 'unknown', 'error': jvm.get('error') or 'JVM check selection unavailable'}
        pair = compare_receipts(jvm, babashka, ns=ns)
    except EVIDENCE_ERRORS as exc:
        pair = {'agree': None}
        jvm = {'error': str(exc)}
    if pair['agree'] is None:
        detail = jvm.get('error') or babashka.get('error') or 'incomplete test evidence'
        print(f'parity: {ns}: {detail}', file=sys.stderr)
    return pair


def run_parity(args, script, root, aliases, result):
    at = datetime.now(timezone.utc).isoformat()
    binary, version, classpath, key = environment(root, aliases)
    result['env_key'] = key
    ready = jvm_command(script, root, aliases, None, 'status')
    if ready['status'] != 'ready':
        if not args.yes_start_jvm:
            raise RuntimeError('No ready warm JVM; rerun parity with --yes-start-jvm to permit startup')
        ready = jvm_command(script, root, aliases, None, 'up')
        if ready['status'] != 'ready':
            raise RuntimeError(ready.get('error') or 'Could not start a warm JVM')
    cache = cache_path(root)
    data = catalog(root, aliases, cache, key, (binary, version))
    candidates = {row['ns'] for row in data['namespaces'] if row['loads'] and row['tests'] > 0}
    names = sorted(candidates - dropped_names(cache, key))
    if not names:
        raise RuntimeError('No census-loadable test namespaces eligible for parity')
    command = bb.runner_command(binary, cache, classpath)
    result['unverified'] = names[args.limit:] if args.limit is not None else []
    for ns in names[:args.limit]:
        pair = namespace_evidence(script, root, aliases, command, ns)
        if pair['agree'] is None:
            result['unverified'].append(ns)
            continue
        result['compared'] += 1
        result['agreed'] += int(pair['agree'])
        result['differed'].extend(pair['differed'])
    result['unverified'].sort()
    if (result['differed'] or not result['unverified']) and (
            data['census_key'] != catalog(root, aliases, cache, key, (binary, version))['census_key']):
        result.update(compared=0, agreed=0, differed=[], unverified=names)
        raise RuntimeError('Census sources changed during parity; rerun parity')
    if result['differed']:
        result['status'] = 'fail'
        names_to_drop = sorted({row['ns'] for row in result['differed']})
        drop(cache, names_to_drop, key, 'parity-differ')
        result['dropped'] = names_to_drop
    elif not result['unverified']:
        path = bb.verified_path(root, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = dict(root=str(root), env_key=key, bb_version=version, namespaces=names, at=at)
        bb.write_atomic(path, json.dumps(record) + '\n')
        result['status'] = 'pass'


def main(command, argv, script, resolve_root, default_aliases):
    start = time.monotonic()
    parser = argparse.ArgumentParser(prog='sublime-loop ' + command)
    parser.add_argument('--root', default='.')
    # INTENT: LOOP-CLI-INTERMIXED-056
    parser.add_argument('--aliases', help='deps aliases used for the focused check')
    if command == 'parity':
        parser.add_argument('--json', action='store_true')
        parser.add_argument('--yes-start-jvm', action='store_true')
        parser.add_argument('--limit', type=int)
    else:
        parser.add_argument('mode', choices=('shadow', 'auto'), nargs='?', default='shadow')
    args = parser.parse_args(argv)
    result = dict(status='unknown', env_key=None, compared=0, agreed=0, differed=[], unverified=[], dropped=[])
    try:
        root = resolve_root(args.root, Path.cwd())
        aliases = default_aliases(root) if args.aliases is None else args.aliases
        if command == 'bb-opt-in':
            opt_in(root, aliases, args.mode)
            print(f'Enabled Babashka {args.mode} in {root}')
            return 0
        if args.limit is not None and args.limit <= 0:
            raise RuntimeError('--limit must be a positive whole number')
        run_parity(args, script, root, aliases, result)
    except EVIDENCE_ERRORS as exc:
        if command == 'bb-opt-in':
            print(f'bb-opt-in: Run sublime-loop parity for the current environment. {exc}', file=sys.stderr)
            return 2
        print(f'parity: {exc}', file=sys.stderr)
    result['wall_s'] = round(time.monotonic() - start, 4)
    if args.json:
        print(json.dumps(result))
    else:
        print('parity {status}: {compared} compared, {agreed} agreed in {wall_s:g}s'.format(**result))
        for row in result['differed']:
            print('{test}: {field} differs (bb={bb}, JVM={jvm})'.format(**row))
        if result['unverified']:
            print('Unverified: ' + ', '.join(result['unverified']))
    return {'pass': 0, 'fail': 1, 'unknown': 2}[result['status']]
