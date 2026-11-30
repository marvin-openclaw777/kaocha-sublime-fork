"""Babashka load census on a project's tools.deps classpath."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from zipfile import BadZipFile, ZipFile

# INTENT: LOOP-BB-CENSUS-040
BB_SCHEMA = 2
SOURCE_SUFFIXES = ('.clj', '.cljc', '.bb')
FORM_TOKEN = re.compile(r"#_|[(){}\[\]\^']|[^\s,(){}\[\]\^']+")
LITERALS = re.compile(r'"(?:[^"\\]|\\.)*"|\\(?:[A-Za-z0-9_]+|.)|;[^\n]*', re.S)
NS_FORM = re.compile(r'\(\s*ns[\s,]+(?:\^(?:""|\{[^}]*\}|[^\s,{}()\[\]]+)[\s,]+)*'
                     r'([^\s,()\[\]{}"\';]+)')
TEST_FORM = re.compile(r'\(\s*(?:[^\s()/]+/)?(?:deftest|defspec)(?=[\s,])')
CAUSE_RULES = (
    ('class-defining-form', r'Unable to resolve symbol: (?:clojure.core/)?definterface\b|'
     r'defrecord/deftype currently only support protocol implementations|No matching clause: \['),
    ('java-class', r'Unable to resolve (?:classname|class|import)\b'),
    ('missing-namespace', r'Could not locate \S+\.bb,'),
    ('unresolved-symbol', r'Unable to resolve symbol'),
)


class CensusError(Exception):
    def __init__(self, cause, detail):
        super().__init__(detail)
        self.cause = cause

def code_text(source):
    return LITERALS.sub(lambda token: ' ' if token[0].startswith(';') else '""', source)

def namespace(source):
    source = code_text(source)
    depth = skip = 0
    for token in FORM_TOKEN.finditer(source):
        value = token[0]
        if depth == 0:
            # Discard, quote and metadata each read the next form before the next declaration.
            if value in ('#_', "'", '^'):
                skip += 1
                continue
            if not skip and value == '(' and (match := NS_FORM.match(source, token.start())):
                return match[1]
            skip = max(0, skip - 1)
        depth += (value in '([{') - (value in ')]}')

def resolve_bb(pin):
    if pin and re.fullmatch(r'\d+\.\d+\.\d+', pin):
        installed = Path.home() / '.local/share/kaocha-sublime/bb' / pin / 'bb'
        if installed.is_file() and os.access(installed, os.X_OK):
            return str(installed)
    return shutil.which('bb')

def parse_version(output):
    match = re.search(r'^babashka v(\d+\.\d+\.\d+)\s*$', output, re.M)
    if not match:
        raise CensusError('bb-version', 'Could not parse bb --version: ' + output.strip())
    return match[1]

def bb_version(binary):
    if binary is None:
        raise CensusError('no-bb', 'No bb executable found')
    try:
        done = subprocess.run([binary, '--version'], check=True, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CensusError('bb-version', str(exc)) from exc
    return parse_version(done.stdout)

def read_classpath(root, aliases, pathfile):
    if pathfile is not None:
        return Path(pathfile).read_bytes().decode().rstrip('\r\n')
    try:
        done = subprocess.run(['clojure', '-Spath', '-M' + aliases], cwd=root,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CensusError('classpath-failed', f'clojure -Spath failed: {exc}') from exc
    if done.returncode:
        raise CensusError('classpath-failed', 'clojure -Spath failed: ' + done.stderr[-2000:].strip())
    return done.stdout.rstrip('\r\n')

def digest(*parts):
    result = hashlib.sha256()
    for part in parts:
        data = part if isinstance(part, bytes) else str(part).encode(errors='surrogateescape')
        result.update(len(data).to_bytes(8, 'big'))
        result.update(data)
    return result.hexdigest()

def source_paths(directories, cache):
    paths = set()
    for directory in directories:
        for parent, folders, files in os.walk(directory):
            folder = Path(parent)
            folders[:] = [name for name in folders if folder / name != cache]
            paths.update(folder / name for name in files
                         if Path(name).suffix in (*SOURCE_SUFFIXES, '.edn') and (folder / name).is_file())
    return sorted(paths)

def census_key(env_key, paths):
    fingerprints = []
    for path in sorted(paths):
        with path.open('rb') as file:
            fingerprints.append(digest(path, hashlib.file_digest(file, 'sha256').digest()))
    return digest(env_key, *fingerprints)

def discover(root, directories, paths):
    rows = {}
    # Within a classpath entry bb prefers .bb, then .clj, then .cljc.
    order = ('.bb', '.clj', '.cljc')
    sources = sorted((p for p in paths if p.suffix in order and p.resolve().is_relative_to(root)),
                     key=lambda p: (order.index(p.suffix), p))
    for directory in (path for path in directories if path.is_relative_to(root)):
        for path in sources:
            if path.is_relative_to(directory):
                source = path.read_text(encoding='utf-8', errors='replace')
                ns = namespace(source)
                if ns and ns not in rows:
                    relative = path.relative_to(root)
                    tests = len(TEST_FORM.findall(code_text(source)))
                    is_test = tests or ns.endswith('-test') or any(p in ('test', 'tests') for p in relative.parts[:-1])
                    rows[ns] = dict(ns=ns, file=str(relative), kind='test' if is_test else 'source', tests=tests)
    return [rows[ns] for ns in sorted(rows)]

def library_lookup(root, entries):
    jar_members = {}
    for entry in entries:
        if entry.suffix == '.jar' and entry.is_file():
            with suppress(BadZipFile, OSError), ZipFile(entry) as archive:
                for name in archive.namelist():
                    if name.endswith(SOURCE_SUFFIXES):
                        jar_members.setdefault(name, entry.name)

    def origin(file):
        if not file or file == 'NO_SOURCE_PATH':
            return None
        if '.jar!/' in file:
            return Path(file.split('!/', 1)[0]).name
        path = Path(file)
        if not path.is_absolute():
            if (root / path).is_file():
                return None
            return jar_members.get(file)
        if path.resolve().is_relative_to(root):
            return None
        gitlib = re.search(r'/\.gitlibs/libs/([^/]+/[^/]+)/', file)
        if gitlib:
            return gitlib[1]
        return next((entry.name for entry in entries if path.is_relative_to(entry)), path.name)

    return origin

def first_cause(stderr, origin, timed_out=False):
    if timed_out:
        return 'timeout', 'Load exceeded 30 seconds'
    header = stderr.partition('----- Error ')[2].partition('\n----- ')[0]
    message = re.search(r'^Message:\s*([^\n]+)', header, re.M)
    location = re.search(r'^Location:\s*([^\n]+)', header, re.M)
    line = message[1] if message else stderr.strip().split('\n', 1)[0][:500]
    detail = line or 'bb exited without a load marker'
    if location:
        detail += '\nLocation: ' + location[1]
        library = origin(re.sub(r':\d+(?::\d+)?$', '', location[1]))
        if library:
            return 'jvm-only-library', f'{detail}\nLibrary: {library}'
    for cause, rule in CAUSE_RULES:
        if re.search(rule, line, re.I):
            return cause, detail
    return 'other', detail

def probe(command, root, origin, row):
    marker = 'census-' + uuid.uuid4().hex
    expression = ('(let [n (symbol ' + json.dumps(row['ns']) + ')] (require n) '
                  '(println "\\n" "' + marker + '" (count (filter (comp :test meta) (vals (ns-interns n))))))')
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen([*command, '-e', expression], cwd=root, start_new_session=True,
                                   stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr)
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            cause, detail = first_cause('', origin, timed_out=True)
        else:
            stdout.seek(0)
            match = re.search(rb'^\s*' + marker.encode() + rb' (\d+)\s*$', stdout.read(), re.M)
            if process.returncode == 0 and match:
                return dict(row, loads=True, tests=int(match[1]), tests_estimated=False, cause=None, detail=None)
            stderr.seek(0)
            cause, detail = first_cause(stderr.read().decode(errors='replace'), origin)
    return dict(row, loads=False, tests_estimated=True, cause=cause, detail=detail)

def write_atomic(path, text):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False, encoding='utf-8') as tmp:
        temporary = Path(tmp.name)
        try:
            tmp.write(text)
            tmp.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

def report(root, cache_path, data, cached):
    rows = data['namespaces']
    ns_load = sum(row['loads'] for row in rows)
    tests_load = sum(row['tests'] for row in rows if row['loads'])
    tests_total = sum(row['tests'] for row in rows)
    causes = dict(Counter(row['cause'] for row in rows if not row['loads']).most_common(3))
    version, pinned = data['bb_version'], data['bb_pinned']
    receipt = dict(schema='dev-loop.v1', command='bb-census', status='ok', root=str(root),
                   bb_version=version, bb_pinned=pinned, cached=cached, cache_path=str(cache_path),
                   namespaces_loadable=ns_load, namespaces_total=len(rows),
                   tests_loadable=tests_load, tests_total=tests_total, top_causes=causes)
    pin = ', pinned' if pinned else ''
    ns_pct = ns_load / len(rows) if rows else 0
    test_pct = tests_load / tests_total if tests_total else 0
    summary = [f'bb census (bb {version}{pin}): {ns_load}/{len(rows)} namespaces load ({ns_pct:.1%}), '
               f'{tests_load}/{tests_total} tests ({test_pct:.1%})']
    summary.extend(f'  {cause}: {count}' for cause, count in causes.items())
    return receipt, '\n'.join(summary)

def census(root, aliases, args):
    pin = None
    with suppress(FileNotFoundError):
        pin = (root / '.bb-version').read_text().strip()
    binary = resolve_bb(pin)
    version = bb_version(binary)
    classpath = read_classpath(root, aliases, args.classpath_file)
    entries = [(root / entry).resolve() for entry in classpath.split(os.pathsep) if entry]
    directories = list(dict.fromkeys(entry for entry in entries if entry.is_dir()))
    env_key = digest((root / 'deps.edn').read_bytes(), aliases, version, classpath, BB_SCHEMA)
    cache = root / '.dev-loop/bb'
    result_path = cache / 'census.json'
    config, classpath_path = cache / 'empty-bb.edn', cache / 'classpath'
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for path, text in ((config, '{}\n'), (classpath_path, classpath)):
            if not path.is_file() or path.read_text() != text:
                write_atomic(path, text)
        paths = source_paths(directories, cache)
        jars = {entry for entry in entries if entry.suffix == '.jar' and entry.is_file()}
        key = census_key(env_key, [*paths, *jars])
        if not args.refresh:
            with suppress(FileNotFoundError, ValueError, KeyError, TypeError):
                previous = json.loads(result_path.read_text())
                if isinstance(previous, dict) and previous.get('census_key') == key:
                    if previous['bb_pinned'] != (pin == version):
                        previous['bb_pinned'] = pin == version
                        write_atomic(result_path, json.dumps(previous, indent=2) + '\n')
                    return report(root, result_path, previous, True)
        command_line = [binary, '--config', str(config), '--classpath', classpath]
        rows = discover(root, directories, paths)
        origin = library_lookup(root, entries)
        with ThreadPoolExecutor(max_workers=max(1, (os.cpu_count() or 1) // 2)) as pool:
            results = list(pool.map(lambda row: probe(command_line, root, origin, row), rows))
        data = dict(census_key=key, env_key=env_key, bb_version=version, bb_pinned=pin == version,
                    namespaces=results)
        write_atomic(result_path, json.dumps(data, indent=2) + '\n')
        return report(root, result_path, data, False)

def main(args, resolve_root, default_aliases):
    cause = 'no-deps-edn'
    try:
        root = resolve_root(args.root, Path.cwd())
        cause = 'io-error'
        aliases = default_aliases(root) if args.aliases is None else args.aliases
        if args.names or not re.fullmatch(r'(:[A-Za-z0-9_.*+!?<>=/-]+)+', aliases):
            raise CensusError('usage', 'bb-census takes no namespace arguments and --aliases must look like :test:dev')
        receipt, summary = census(root, aliases, args)
    except (CensusError, OSError, UnicodeError, RuntimeError) as exc:
        receipt = dict(schema='dev-loop.v1', command='bb-census', status='unknown',
                       cause=getattr(exc, 'cause', cause), error=str(exc))
        summary = str(exc)
    print(json.dumps(receipt))
    print(summary, file=sys.stderr)
    return 0 if receipt['status'] == 'ok' else 2
