"""Best-effort focused-check statistics and the stats CLI."""
import argparse
from collections import Counter, defaultdict
from contextlib import suppress
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
from statistics import median
import sys
import tempfile


# INTENT: LOOP-BB-STATS-041
RUNTIMES = ('bb', 'jvm', 'shadow')
JVM_GB = 1
JVM_GB_SOURCE = 'Part A (Anvil, 978 MiB idle PSS after 20 checks)'
IDLE_WINDOW = timedelta(minutes=15)
FOCUS_FILE = os.environ.pop('KAOCHA_SUBLIME_FOCUS_FILE', None)
FOCUS_ROUTE_FILE = os.environ.pop('KAOCHA_SUBLIME_FOCUS_ROUTE_FILE', None)


# INTENT: LOOP-BB-STATS-ISOLATION-052
def stats_path():
    state = os.environ.get('KAOCHA_SUBLIME_STATE_DIR') or '~/.local/state/kaocha-sublime'
    return Path(state).expanduser() / 'stats.jsonl'


def encode_line(row):
    def encode(data):
        return (json.dumps(data, separators=(',', ':'), ensure_ascii=False,
                           allow_nan=False) + '\n').encode('utf-8', 'backslashreplace')

    payload = encode(row)
    if len(payload) >= 4096:
        shortened = {key: value[:256] if isinstance(value, str) else value
                     for key, value in row.items()}
        shortened['targets'] = [target[:128] for target in row.get('targets', [])[:4]]
        shortened['truncated'] = True
        payload = encode(shortened)
        if len(payload) >= 4096:
            raise ValueError('stats line is too large')
    return payload


# INTENT: LOOP-BB-STATS-SEAT-054
def append_check(row):
    """Publish a complete line in one O_APPEND write. Claim pending errors by rename."""
    claims = []
    try:
        path = stats_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        for marker in path.parent.glob('stats-error-*'):
            claim = marker.with_name('.' + marker.name)
            with suppress(FileNotFoundError):
                marker.rename(claim)
                claims.append((claim, marker))
        row = dict(row)
        seat = os.environ.get('KAOCHA_SUBLIME_SEAT') or os.environ.get('CD_SELF_HANDLE')
        if seat:
            row['seat'] = seat[:64]
        if claims:
            row['log_errors'] = len(claims)
        payload = encode_line(row)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NONBLOCK, 0o600)
        try:
            if os.write(fd, payload) != len(payload):
                raise OSError('short stats write')
        finally:
            os.close(fd)
    except (OSError, RuntimeError, TypeError, ValueError):
        for claim, marker in claims:
            with suppress(OSError):
                claim.rename(marker)
        with suppress(OSError, RuntimeError):
            fd, _ = tempfile.mkstemp(prefix='stats-error-', dir=stats_path().parent)
            os.close(fd)
    else:
        for claim, _ in claims:
            with suppress(OSError):
                claim.unlink()


def project_name(root):
    return next((parent.name for parent in (root, *root.parents)
                 if (parent / '.git').exists()), root.name)


# INTENT: LOOP-BB-LAZY-047
def record_bb(receipt, auto, running):
    if receipt['root'] is None:
        return
    with suppress(OSError, RuntimeError, ValueError):
        root = Path(receipt['root'])
        append_check(dict(at=datetime.now(timezone.utc).isoformat(), root=str(root),
                          repo=project_name(root), runtime='bb',
                          route_reason='verified' if auto else 'explicit-bb',
                          targets=receipt['checks'], status=receipt['status'], counts=receipt['counts'],
                          wall_s=receipt['wall_s'], jvm_running=running, jvm_started=False,
                          bb_version=receipt['bb_version'], env_key=receipt['env_key']))


def record_route_reason(reason):
    if FOCUS_ROUTE_FILE:
        with suppress(OSError, UnicodeError):
            Path(FOCUS_ROUTE_FILE).write_text(' '.join(reason.split()), encoding='utf-8')


def jvm_row(receipt, targets, running, started, env_key):
    root = Path(receipt['root'])
    row = dict(at=datetime.now(timezone.utc).isoformat(), root=str(root), repo=project_name(root),
                runtime='jvm', route_reason=receipt.get('route_reason', 'default-jvm'),
                targets=targets, status=receipt['status'], counts=receipt.get('counts'),
                wall_s=receipt.get('wall_s'), jvm_running=running, jvm_started=started,
                bb_version=None, env_key=env_key)
    if receipt.get('wrapper_receipt'):
        row['check_id'] = Path(receipt['wrapper_receipt']).name
    return row


def record_receipt(loop, command, targets, receipt):
    """Called after publishing the regular receipt. test-focus includes retries and boot."""
    if command not in ('status', 'up', 'check') or (command != 'check' and not FOCUS_FILE):
        return
    with suppress(OSError, RuntimeError, TypeError, ValueError, KeyError):
        if FOCUS_FILE:
            with open(FOCUS_FILE, 'a') as state:
                step = dict(command=command, root=str(loop.root), running=loop.stats_running,
                            started=loop.stats_started, env_key=loop.stats_env_key, targets=targets)
                if step['started']:
                    step['started_at'] = datetime.now(timezone.utc).isoformat()
                state.write(json.dumps(step) + '\n')
        else:
            append_check(jvm_row(receipt, targets, loop.stats_running, False, loop.stats_env_key))


def record_focus(state_path, args):
    with open(state_path) as state:
        steps = [json.loads(line) for line in state]
    receipt = json.load(sys.stdin)
    if not steps:
        return
    receipt.setdefault('root', steps[0]['root'])
    last = steps[-1]
    targets = last['targets'] if last['command'] == 'check' else [
        target for arg in args for target in arg.split(',') if target]
    boot = next((step for step in steps if step['started']), None)
    row = jvm_row(receipt, targets, steps[0]['running'], boot is not None, last['env_key'])
    if boot and boot.get('started_at'):
        row['jvm_started_at'] = boot['started_at']
    if FOCUS_ROUTE_FILE:
        with suppress(OSError, UnicodeError):
            if reason := Path(FOCUS_ROUTE_FILE).read_text(encoding='utf-8'):
                row['route_reason'] = reason
    append_check(row)


def duration(value):
    match = re.fullmatch(r'([1-9][0-9]{0,6})([smhdw])', value)
    if not match:
        raise argparse.ArgumentTypeError('expected a positive duration such as 24h')
    return timedelta(**{dict(s='seconds', m='minutes', h='hours', d='days', w='weeks')
                        [match[2]]: int(match[1])})


def read_checks(root, since, now, *, replay_id=None):
    scoped_root = os.path.realpath(root) if root is not None else None
    with suppress(FileNotFoundError):
        with stats_path().open(encoding='utf-8', errors='replace') as lines:
            for line in lines:
                with suppress(ValueError, TypeError, KeyError, OverflowError):
                    row = json.loads(line)
                    at = datetime.fromisoformat(row['at'])
                    if replay_id is not None and (row.get('replay') is not True or row.get('replay_id') != replay_id):
                        continue
                    if (isinstance(row['root'], str) and row['runtime'] in RUNTIMES
                            and at.tzinfo is not None and (since is None or now - at <= since)):
                        row['root'] = os.path.realpath(row['root'])
                        if scoped_root is None or row['root'] == scoped_root:
                            yield at, row


def report_checks(checks):
    by_root = defaultdict(list)
    times = {runtime: [] for runtime in RUNTIMES}
    replay_times = {'bb': [], 'jvm': []}
    reasons, counts, seats = Counter(), Counter(), Counter()
    eligible = served = disagreements = avoided = paired = 0
    namespaces = set()
    memory_minutes = 0
    # INTENT: LOOP-BB-SHADOW-044
    checks = list(checks)
    jvm_ids = {(row['root'], row['check_id']) for _, row in checks
               if row['runtime'] == 'jvm' and isinstance(row.get('check_id'), str)}
    shadow = Counter(agree=0, disagree=0, skipped=0)
    shadow_savings = []
    for at, row in checks:
        runtime = row['runtime']
        counts[runtime] += 1
        seat = row.get('seat')
        if isinstance(seat, str) and seat:
            seats[seat] += 1
        wall = row.get('wall_s')
        if type(wall) in (int, float) and 0 <= wall < math.inf:
            times[runtime].append(wall)
        linked = (runtime == 'shadow' and isinstance(row.get('check_id'), str)
                  and (row['root'], row['check_id']) in jvm_ids)
        paired += linked
        if not linked:
            by_root[row['root']].append((at, row))
        served += runtime == 'bb'
        could_serve = runtime == 'bb' or row.get('replay_eligible') is True
        if runtime == 'shadow':
            agree = row.get('agree')
            shadow['agree' if agree is True else 'disagree' if agree is False else 'skipped'] += 1
            # Older stats lines have no skip_reason and counted all shadow runs as eligible.
            could_serve |= 'skip_reason' not in row or agree is True
            if agree is True and isinstance(row.get('bb'), dict):
                bb_wall = row['bb'].get('wall_s')
                if all(type(t) in (int, float) and 0 <= t < math.inf for t in (wall, bb_wall)):
                    shadow_savings.append(wall - bb_wall)
        eligible += could_serve
        if row.get('replay') is True and row.get('replay_eligible') is True:
            for side, samples in replay_times.items():
                pair = row.get(side)
                sample = pair.get('wall_s') if isinstance(pair, dict) else None
                if type(sample) in (int, float) and 0 <= sample < math.inf:
                    samples.append(sample)
        if runtime == 'shadow' and row.get('agree') is False:
            disagreements += 1
            targets = row.get('targets')
            if isinstance(targets, list):
                namespaces.update(t.split('/', 1)[0] for t in targets if isinstance(t, str))
        reason = row.get('route_reason')
        if runtime == 'jvm' and isinstance(reason, str) and reason:
            reasons[reason] += 1

    no_start, starts = [], {}
    for root, rows in sorted(by_root.items()):
        # A session is the selected period of check rows, including older rows without
        # a boot timestamp. Any explicit start counts, even if the JVM was later retired.
        ordered = sorted(rows, key=lambda item: item[0])
        first = next((row for _, row in ordered if row.get('jvm_started') is True), None)
        if first is not None:
            targets = first.get('targets')
            namespaces_started = (list(dict.fromkeys(t.partition('/')[0] for t in targets if isinstance(t, str)))
                                  if isinstance(targets, list) else [])
            starts[root] = dict(at=first.get('jvm_started_at') or first['at'],
                                namespaces=namespaces_started,
                                route_reason=first.get('route_reason') or 'unknown route')
        elif all(row.get('jvm_started') is False for _, row in rows):
            no_start.append(root)
        # Reverse scan finds each candidate's next JVM check in one pass.
        next_jvm = None
        candidates = []
        for at, row in reversed(ordered):
            if row['runtime'] in ('jvm', 'shadow'):
                next_jvm = at
            elif row.get('jvm_running') is False and row.get('jvm_started') is False:
                candidates.append((at, min(at + IDLE_WINDOW, next_jvm or at + IDLE_WINDOW)))
        until = None
        for at, end in reversed(candidates):
            if until is None or at >= until:
                avoided += 1
                memory_minutes += JVM_GB * (end - at).total_seconds() / 60
                until = end

    runtimes = {}
    for runtime, samples in times.items():
        samples.sort()
        runtimes[runtime] = dict(checks=counts[runtime], median_s=median(samples) if samples else None,
                                 p90_s=samples[math.ceil(.9 * len(samples)) - 1] if samples else None)
    total = sum(counts.values()) - paired
    return dict(runtimes=runtimes, bb_share=served / total if total else 0,
                bb_eligible_share=eligible / total if total else 0, jvm_starts_avoided=avoided,
                jvm_gb_minutes_not_held=round(memory_minutes, 6), jvm_gb=JVM_GB,
                jvm_gb_source=JVM_GB_SOURCE,
                disagreements=dict(checks=disagreements, namespaces=sorted(namespaces)),
                shadow=dict(shadow), shadow_median_savings_s=median(shadow_savings) if shadow_savings else None,
                jvm_route_reasons=dict(sorted(reasons.items(), key=lambda pair: (-pair[1], pair[0]))[:5]),
                by_seat=dict(sorted(seats.items())),
                roots_without_jvm_start=no_start, jvm_starts=starts,
                **({'replay_medians_s': {side: median(samples) if samples else None
                                         for side, samples in replay_times.items()}}
                   if any(replay_times.values()) else {}))


def print_report(report):
    def seconds(value):
        return 'n/a' if value is None else f'{value:.3f} s'

    for runtime, data in report['runtimes'].items():
        print(f"{runtime}: {data['checks']} checks, median {seconds(data['median_s'])}, "
              f"p90 {seconds(data['p90_s'])}")
    if excluded := report.get('excluded_temp_roots'):
        print(f"Excluded: {excluded} checks in temporary roots (the tool's own tests); "
              "--include-temp-roots counts them")
    if seats := report['by_seat']:
        print('By seat:')
        for seat, count in seats.items():
            print(f'  {seat}: {count}')
    print(f"Served by bb: {report['bb_share']:.1%}")
    print(f"Could be served by bb: {report['bb_eligible_share']:.1%}")
    print(f"JVM starts avoided: {report['jvm_starts_avoided']}")
    print(f"GB-minutes of JVM not held: {report['jvm_gb_minutes_not_held']:.2f} "
          f"({report['jvm_gb']} GB, {report['jvm_gb_source']})")
    shadow = report['shadow']
    print(f"Shadow: {shadow['agree']} agree, {shadow['disagree']} disagree, {shadow['skipped']} skipped")
    print(f"Shadow median JVM minus bb time: {seconds(report['shadow_median_savings_s'])}")
    if pairs := report.get('replay_medians_s'):
        print(f"Replay eligible medians: bb {seconds(pairs['bb'])}, JVM {seconds(pairs['jvm'])}")
    disagreement = report['disagreements']
    names = ', '.join(disagreement['namespaces'])
    print(f"Disagreements: {disagreement['checks']}" + (f' ({names})' if names else ''))
    reasons = report['jvm_route_reasons']
    print('Top JVM route reasons:' + ('' if reasons else ' none'))
    for reason, count in reasons.items():
        print(f'  {reason}: {count}')
    if period := report.get('session_period'):
        print(f'A session is the period shown ({period}).')
    for root in report['roots_without_jvm_start']:
        print(f'{root}: no JVM started this session')
    for root, start in report['jvm_starts'].items():
        targets = ', '.join(start['namespaces']) or 'an unspecified namespace'
        print(f"{root}: JVM started at {start['at']} by {targets} ({start['route_reason']})")


# INTENT: LOOP-BB-STATS-TEMP-053
def temp_root_prefixes():
    prefixes = {Path('/tmp').resolve(), Path(tempfile.gettempdir()).resolve()}
    # A configured temp subdirectory can be filtered, but /var/tmp as a
    # whole also holds real benchmark checkouts.
    prefixes.discard(Path('/var/tmp').resolve())
    return prefixes


# INTENT: LOOP-BB-STATS-SCOPE-056
def stats_command(argv, resolve_root, git_toplevel):
    parser = argparse.ArgumentParser(prog='sublime-loop stats')
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument('--root', metavar='DIR')
    scope.add_argument('--all', action='store_true')
    parser.add_argument('--include-temp-roots', action='store_true',
                        help='include temporary roots when reporting across all roots')
    parser.add_argument('--since', metavar='24h')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    try:
        since = duration(args.since) if args.since is not None else None
    except argparse.ArgumentTypeError as exc:
        parser.error(f'argument --since: {exc}')
    cwd = Path.cwd()
    if args.all:
        root = None
    elif args.root is None:
        root = cwd if (cwd / 'deps.edn').is_file() else git_toplevel(cwd) or cwd
    else:
        try:
            root = resolve_root(args.root, cwd)
        except RuntimeError:
            root = (cwd / args.root).resolve()
    try:
        root = os.path.realpath(root) if root is not None else None
        prefixes = temp_root_prefixes() if args.all and not args.include_temp_roots else ()
        checks = []
        other_roots_have_checks = False
        excluded = 0
        # read_checks applies realpath to every stored root before yielding it.
        for at, row in read_checks(None, since, datetime.now(timezone.utc)):
            if root is not None and row['root'] != root:
                other_roots_have_checks = True
            elif any(Path(row['root']).is_relative_to(prefix) for prefix in prefixes):
                excluded += 1
            else:
                checks.append((at, row))
        report = report_checks(checks)
        report['excluded_temp_roots'] = excluded
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(2, f'sublime-loop stats: {exc}\n')
    report['session_period'] = (f'--since {args.since}' if args.since is not None else 'all recorded checks')
    if args.json:
        print(json.dumps(report))
    else:
        print('Stats across all roots' if root is None else f'Stats for root {root!r}')
        if not checks and other_roots_have_checks:
            print('No checks for this root in the selected period, but other roots have checks. '
                  'Use --root DIR or --all.')
        print_report(report)
    return 0


if __name__ == '__main__':
    with suppress(OSError, RuntimeError, TypeError, ValueError, KeyError):
        record_focus(sys.argv[1], sys.argv[2:])
