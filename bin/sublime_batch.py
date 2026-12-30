"""Scheduling and evidence for independent test JVMs."""
from contextlib import contextmanager, ExitStack
import fcntl
import json


# INTENT: LOOP-SLOTS-068
@contextmanager
def slots(state, requested, limit):
    state.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        reserved = []
        for i in range(limit):
            lock = stack.enter_context((state / f'worker-{i}').open('a'))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock.close()
                continue
            # INTENT: LOOP-CANCEL-071
            reserved.append(lock.fileno())
            if len(reserved) == requested:
                break
        yield tuple(reserved)


# INTENT: LOOP-BATCH-067
def read(path):
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def schedule(jobs, history):
    times = read(history)
    return sorted(jobs, key=lambda n: times[n] if isinstance(times.get(n), (float, int)) else 0,
                  reverse=True)


def results(directory, jobs, codes):
    rows = []
    for i, job in enumerate(jobs):
        row = read(directory / f'{i}.json')
        counts = row.get('counts') or {}
        if (row.get('target') != job or row.get('status') not in ('pass', 'fail', 'unknown')
                or (row['status'] == 'pass' and
                    (not isinstance(counts, dict) or type(counts.get('tests')) is not int
                     or type(counts.get('assertions')) is not int or counts['assertions'] <= 0
                     or counts['tests'] <= 0 or counts.get('error') != 0 or counts.get('fail') != 0))):
            row = dict(target=job, status='unknown', error='missing or inconsistent result')
        rows.append(row)
    statuses = {row['status'] for row in rows}
    status = 'unknown' if any(codes) or 'unknown' in statuses else 'fail' if 'fail' in statuses else 'pass'
    return dict(status=status, results=rows, workers=codes, directory=str(directory), authority=False)
