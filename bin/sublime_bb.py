"""Babashka census and focused checks on the project's tools.deps classpath."""
from collections import Counter, namedtuple
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
from datetime import datetime, timezone
import fcntl
import hashlib
from itertools import chain
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import uuid
from zipfile import BadZipFile, ZipFile

from sublime_stats import record_bb, record_route_reason

# INTENT: LOOP-BB-CENSUS-040
BB_SCHEMA = 6
SOURCE_SUFFIXES = ('.bb', '.clj', '.cljc')
SourceFiles = namedtuple('SourceFiles', 'paths_by_root links_skipped dangling_links')
CensusClasspath = namedtuple('CensusClasspath', 'text entries directories jars errors dangling_links')
LITERALS = re.compile(r'"(?:[^"\\]|\\.)*"|\\(?:[A-Za-z0-9_]+|.)|;[^\n]*', re.S)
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

NS_READER = """(require '[cheshire.core :as json] '[clojure.java.io :as io])
(defn namespace-in [file]
  (try
    (with-open [reader (java.io.PushbackReader. (io/reader file :encoding "UTF-8"))]
      (binding [*read-eval* false *default-data-reader-fn* tagged-literal]
        (loop [eof (Object.)]
          (let [form (read {:read-cond :allow :features #{:bb :clj} :eof eof} reader)]
            (cond
              (identical? eof form) {:cause "no-ns" :error "No top-level ns form"}
              (and (list? form) (= 'ns (first form)))
              (if (symbol? (second form)) (str (second form)) {:error "Expected a namespace symbol"})
              :else (recur eof))))))
    (catch Exception e {:error (ex-message e)})))
(println (json/generate-string (into {} (map (juxt identity namespace-in) (json/parse-string (slurp *in*))))))"""

def command_output(command, cause, timeout, *, root=None, stdin_text=None):
    try:
        result = subprocess.run(command, cwd=root, input=stdin_text, capture_output=True, encoding='utf-8',
                                timeout=timeout, stdin=subprocess.DEVNULL if stdin_text is None else None)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CensusError(cause, str(exc)) from exc
    if result.returncode:
        raise CensusError(cause, result.stderr[-2000:].strip() or f'{command[0]} exited {result.returncode}')
    return result.stdout

def resolve_bb(pin):
    if pin and re.fullmatch(r'\d+\.\d+\.\d+', pin):
        installed = Path.home() / '.local/share/kaocha-sublime/bb' / pin / 'bb'
        if installed.is_file() and os.access(installed, os.X_OK):
            return str(installed)
    return shutil.which('bb')

def parse_version(output):
    if not (match := re.search(r'^babashka v(\d+\.\d+\.\d+)\s*$', output, re.M)):
        raise CensusError('bb-version', 'Could not parse bb --version: ' + output.strip())
    return match[1]

def bb_version(binary):
    if binary is None:
        raise CensusError('no-bb', 'No bb executable found')
    return parse_version(command_output([binary, '--version'], 'bb-version', 10))

def read_classpath(root, aliases, pathfile):
    if pathfile is not None:
        return Path(pathfile).read_bytes().decode().rstrip('\r\n')
    return command_output(['clojure', '-Spath', '-M' + aliases], 'classpath-failed', 120, root=root).rstrip('\r\n')

def digest(*parts):
    result = hashlib.sha256()
    for part in parts:
        data = part if isinstance(part, bytes) else str(part).encode(errors='surrogateescape')
        result.update(len(data).to_bytes(8, 'big'))
        result.update(data)
    return result.hexdigest()

def environment_key(root, deps, aliases, version, classpath):
    normalized = []
    for entry in classpath.split(os.pathsep):
        path = project_visible(root, Path(os.path.abspath(root / entry)))
        normalized.append(str(path.relative_to(root) if path.is_relative_to(root) else path))
    return digest(deps, aliases, version, os.pathsep.join(normalized), BB_SCHEMA)


def verified_path(root, key):
    project = hashlib.sha256(bytes(root.resolve())).hexdigest()[:16]
    return Path.home() / '.local/state/kaocha-sublime/bb/verified' / project / (key + '.json')


# INTENT: ksf25
# INTENT: LOOP-BB-CENSUS-040
def source_stat(path, dangling_links, *, allow_missing=False):
    try:
        return path.stat()
    except FileNotFoundError:
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            if allow_missing:  # tools.deps may list a path that has yet to be created.
                return None
        else:
            if stat.S_ISLNK(mode):
                dangling_links.add(path)
                return None
        raise


def source_files(classpath, *, cache=None):
    paths_by_root, errors = {}, []
    dangling_links = set()
    links_skipped = 0

    def visit(path):
        nonlocal links_skipped
        try:
            info = source_stat(path, dangling_links)
        except OSError as exc:
            errors.append(exc)
            return False
        if info is None:
            return False
        inode = info.st_dev, info.st_ino
        if inode in visited:
            links_skipped += 1
            return False
        visited.add(inode)
        return True

    for root in classpath:
        visited = set()
        if root == cache or not visit(root):
            continue
        paths = paths_by_root[root] = []
        for parent, folders, files in os.walk(root, followlinks=True, onerror=errors.append):
            folder = Path(parent)
            folders[:] = [name for name in sorted(folders) if folder / name != cache and visit(folder / name)]
            for name in files:
                path = folder / name
                # walk can classify a link whose stat failed as a non-directory.
                try:
                    info = source_stat(path, dangling_links)
                    if info is not None and stat.S_ISREG(info.st_mode) and path.suffix in (*SOURCE_SUFFIXES, '.edn'):
                        paths.append(path)
                except OSError as exc:
                    errors.append(exc)
    return SourceFiles(paths_by_root, links_skipped, dangling_links), errors

def source_unreadable(errors):
    return CensusError('source-unreadable', '; '.join(str(error) for error in errors[:5]))

def census_key(env_key, paths, jars=()):
    fingerprints = []
    for path in sorted(paths):
        with path.open('rb') as file:
            source_hash = hashlib.sha256()
            for chunk in iter(lambda: file.read(1024 * 1024), b''):
                source_hash.update(chunk)
            content = source_hash.digest()
        fingerprints.append(digest(path, content))
    for jar in sorted(jars):
        info = jar.stat()
        fingerprints.append(digest(jar, info.st_size, info.st_mtime_ns))
    return digest(env_key, *fingerprints)

def discover(command, root, paths_by_root):
    # Within a classpath entry bb prefers .bb, then .clj, then .cljc.
    files = {}
    for directory, paths in paths_by_root.items():
        if directory.is_relative_to(root):
            sources = sorted((p for p in paths if p.suffix in SOURCE_SUFFIXES),
                             key=lambda p: (SOURCE_SUFFIXES.index(p.suffix), p))
            files.update(dict.fromkeys(str(p.relative_to(root)) for p in sources))
    output = command_output([*command, '-e', NS_READER], 'ns-reader-failed', 30,
                            root=root, stdin_text=json.dumps(list(files)))
    try:
        names = json.loads(output)
    except ValueError as exc:
        raise CensusError('ns-reader-failed', str(exc)) from exc
    rows, failures = {}, []
    for file in files:
        name = names[file]
        ns = name if isinstance(name, str) else None
        if ns in rows:
            continue
        source = (root / file).read_text(encoding='utf-8', errors='replace')
        tests = len(TEST_FORM.findall(LITERALS.sub(lambda m: ' ' if m[0].startswith(';') else '""', source)))
        is_test = tests or (ns and ns.endswith('-test')) or {'test', 'tests'}.intersection(Path(file).parts[:-1])
        row = dict(ns=ns, file=file, kind='test' if is_test else 'source', tests=tests)
        if ns is None:
            failures.append(dict(row, loads=False, tests_estimated=True,
                                 cause=name.get('cause', 'unreadable'), detail=name['error']))
        else:
            rows[ns] = row
    return [rows[ns] for ns in sorted(rows)] + failures

def library_lookup(root, entries, jars):
    jar_members = {}
    for jar in jars:
        with suppress(BadZipFile, OSError), ZipFile(jar) as archive:
            for name in archive.namelist():
                if name.endswith(SOURCE_SUFFIXES):
                    jar_members.setdefault(name, jar.name)

    def origin(file):
        if not file or file == 'NO_SOURCE_PATH':
            return None
        if '.jar!/' in file:
            return Path(file.split('!/', 1)[0]).name
        path = Path(file)
        if not path.is_absolute():
            return None if (root / path).is_file() else jar_members.get(file)
        if path.resolve().is_relative_to(root):
            return None
        if gitlib := re.search(r'/\.gitlibs/libs/([^/]+/[^/]+)/', file):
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
        if library := origin(re.sub(r':\d+(?::\d+)?$', '', location[1])):
            return 'jvm-only-library', f'{detail}\nLibrary: {library}'
    for cause, rule in CAUSE_RULES:
        if re.search(rule, line, re.I):
            return cause, detail
    return 'other', detail

def probe(command, root, origin, row, *, new_session=True):
    if row['ns'] is None:
        return row
    marker = 'census-' + uuid.uuid4().hex
    expression = ('(let [n (symbol ' + json.dumps(row['ns']) + ')] (require n) '
                  '(println "\\n" "' + marker + '" (count (filter (comp :test meta) (vals (ns-interns n))))))')
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen([*command, '-e', expression], cwd=root, start_new_session=new_session,
                                   stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr)
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                if new_session:
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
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
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        temporary = Path(directory) / path.name
        temporary.touch(mode=0o600)
        temporary.write_text(text, encoding='utf-8')
        temporary.replace(path)

# INTENT: LOOP-BB-DANGLING-WARN-051
def report(root, cache_path, data, cached, links_skipped=0, dangling_links=()):
    rows = data['namespaces']
    ns_load = sum(row['loads'] for row in rows)
    tests_load = sum(row['tests'] for row in rows if row['loads'])
    tests_total = sum(row['tests'] for row in rows)
    causes = dict(Counter(row['cause'] for row in rows if not row['loads']).most_common(3))
    version, pinned = data['bb_version'], data['bb_pinned']
    receipt = dict(schema='dev-loop.v1', command='bb-census', status='ok', root=str(root),
                   bb_version=version, bb_pinned=pinned, cached=cached, cache_path=str(cache_path),
                   namespaces_loadable=ns_load, namespaces_total=len(rows),
                   tests_loadable=tests_load, tests_total=tests_total, top_causes=causes, links_skipped=links_skipped)
    label = f'{version}, pinned' if pinned else version
    summary = [f'bb census (bb {label}): {ns_load}/{len(rows)} namespaces load ({ns_load / max(len(rows), 1):.1%}), '
               f'{tests_load}/{tests_total} tests ({tests_load / max(tests_total, 1):.1%})']
    summary.extend(f'  {cause}: {count}' for cause, count in causes.items())
    if dangling_links:
        paths = sorted({os.path.relpath(link, root) for link in dangling_links})
        receipt['dangling_links'] = paths
        detail = [f'dangling-link: {path}' for path in paths]
        receipt['detail'] = '\n'.join(detail)
        summary.append('  warning: dangling symlinks skipped')
        summary.extend(f'  {line}' for line in detail)
    return receipt, '\n'.join(summary)

def project_visible(root, entry):
    """An absolute classpath entry that reaches the project through a link, named under `root`."""
    # INTENT: LOOP-BB-CENSUS-040
    if entry.is_relative_to(root):
        return entry
    real = Path(os.path.realpath(entry))
    return root / real.relative_to(root) if real.is_relative_to(root) else entry

def census_classpath(root, aliases, args):
    classpath = read_classpath(root, aliases, args.classpath_file)
    entries = list(dict.fromkeys(project_visible(root, root / entry)
                                 for entry in classpath.split(os.pathsep) if entry))
    directories, jars, errors = [], [], []
    dangling_links = set()
    for entry in entries:
        try:
            info = source_stat(entry, dangling_links, allow_missing=True)
            if info is None:
                continue
            if '..' in entry.parts:
                entry = entry.resolve(strict=True)
        except OSError as exc:
            errors.append(exc)
        else:
            if stat.S_ISDIR(info.st_mode):
                directories.append(entry)
            elif stat.S_ISREG(info.st_mode) and entry.suffix == '.jar':
                jars.append(entry)
    return CensusClasspath(classpath, entries, directories, jars, errors, dangling_links)


def census(root, aliases, args, *, pinned=None, only_missing=False, new_session=True):
    cache = root / '.dev-loop/bb'
    result_path = cache / 'census.json'
    config, classpath_path = cache / 'empty-bb.edn', cache / 'classpath'
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if only_missing:
            if census_exists(cache):
                return None
            pinned = pinned_bb(root, cache, require_pin=True)
        pin = None
        with suppress(FileNotFoundError):
            pin = (root / '.bb-version').read_text().strip()
        if pinned is None:
            binary = resolve_bb(pin)
            pinned = binary, bb_version(binary)
        binary, version = pinned
        classpath = census_classpath(root, aliases, args)
        env_key = environment_key(root, (root / 'deps.edn').read_bytes(), aliases, version, classpath.text)
        for path, text in ((config, '{}\n'), (classpath_path, classpath.text)):
            if not path.is_file() or path.read_text() != text:
                write_atomic(path, text)
        sources, traversal_errors = source_files(classpath.directories, cache=cache)
        errors = classpath.errors + traversal_errors
        if errors:
            raise source_unreadable(errors)
        # Use the current walk for detail even when the source contents are cached.
        dangling_links = classpath.dangling_links | sources.dangling_links
        try:
            key = census_key(env_key, chain.from_iterable(sources.paths_by_root.values()), classpath.jars)
        except OSError as exc:
            raise source_unreadable([exc]) from exc
        if not args.refresh:
            with suppress(FileNotFoundError, ValueError, KeyError, TypeError):
                previous = json.loads(result_path.read_text())
                if isinstance(previous, dict) and previous.get('census_key') == key:
                    if previous['bb_pinned'] != (pin == version):
                        previous['bb_pinned'] = pin == version
                        write_atomic(result_path, json.dumps(previous, indent=2) + '\n')
                    return report(root, result_path, previous, True, sources.links_skipped, dangling_links)
        command = [binary, '--config', str(config), '--classpath']
        try:
            rows = discover([*command, ''], root, sources.paths_by_root)
        except OSError as exc:
            raise source_unreadable([exc]) from exc
        origin = library_lookup(root, classpath.entries, classpath.jars)
        with ThreadPoolExecutor(max_workers=max(1, (os.cpu_count() or 1) // 2)) as pool:
            results = list(pool.map(lambda row: probe([*command, classpath.text], root, origin, row,
                                                      new_session=new_session), rows))
        data = dict(census_key=key, env_key=env_key, bb_version=version, bb_pinned=pin == version,
                    namespaces=results)
        write_atomic(result_path, json.dumps(data, indent=2) + '\n')
        return report(root, result_path, data, False, sources.links_skipped, dangling_links)


# INTENT: LOOP-BB-FIRST-CENSUS-050
def census_exists(cache):
    try:
        (cache / 'census.json').stat()
        (cache / 'classpath').stat()
    except FileNotFoundError:
        return False
    return True


def ensure_census(root, cache, aliases, *, new_session=True):
    try:
        if not census_exists(cache):
            if not re.fullmatch(r'(:[A-Za-z0-9_.*+!?<>=/-]+)+', aliases):
                raise CensusError('usage', '--aliases must look like :test:dev')
            args = SimpleNamespace(refresh=False, classpath_file=None)
            census(root, aliases, args, only_missing=True, new_session=new_session)
    except (CensusError, OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        command = shlex.join(['sublime-loop', 'bb-census', '--root', str(root), '--aliases', aliases])
        detail = ' '.join(str(exc).splitlines())
        cause = getattr(exc, 'cause', None)
        reason = cause if cause in ('no-bb', 'no-pin', 'pin-mismatch') else 'no-census'
        raise CensusError(reason, f'could not build census ({detail}); run {command}') from exc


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


# INTENT: LOOP-BB-AUTHORITY-039
def check_version(binary, cache):
    path = Path(binary).resolve()
    stat = path.stat()
    key = [str(path), stat.st_mtime_ns, stat.st_size]
    version_file = cache / 'bb-version.json'
    with suppress(FileNotFoundError, ValueError, TypeError):
        saved_key, version = json.loads(version_file.read_text())
        if saved_key == key and isinstance(version, str):
            return version
    version = bb_version(binary)
    write_atomic(version_file, json.dumps([key, version]))
    return version


# INTENT: ksf15
# INTENT: LOOP-BB-PIN-042
def pinned_bb(root, cache, *, require_pin):
    pin_file = root / '.bb-version'
    pin = pin_file.read_text().strip() if pin_file.is_file() else ''
    if not pin and not require_pin:
        binary = resolve_bb(None)
        if binary is None:
            raise CensusError('no-bb', 'No bb executable found')
        return binary, check_version(binary, cache)
    install = ('bash <(curl -fsSL https://raw.githubusercontent.com/babashka/babashka/master/install)'
               ' --version {pin} --dir ~/.local/share/kaocha-sublime/bb/{pin}')
    if not re.fullmatch(r'\d+\.\d+\.\d+', pin):
        raise CensusError('no-pin', 'Set an exact version in .bb-version and replace <pin> below:\n'
                          + install.format(pin='<pin>'))
    failures = []
    for binary in dict.fromkeys(filter(None, (resolve_bb(pin), shutil.which('bb')))):
        try:
            version = check_version(binary, cache)
        except (CensusError, OSError) as exc:
            failures.append(str(exc))
        else:
            if version == pin:
                return binary, version
            failures.append(f'found babashka {version}')
    detail = '; '.join(failures) or 'no bb executable found'
    raise CensusError('pin-mismatch' if failures else 'no-bb',
                      f'.bb-version requires babashka {pin}; {detail}\n' + install.format(pin=pin))


def checkout_classpath(root, cache, deps, aliases, version, auto):
    try:
        data = json.loads((cache / 'census.json').read_text())
        classpath = (cache / 'classpath').read_text()
    except FileNotFoundError:
        if not auto:
            raise CensusError('no-census', 'Run sublime-loop bb-census for this root and aliases first') from None
    else:
        key = environment_key(root, deps, aliases, version, classpath)
        if not isinstance(data, dict):
            raise CensusError('stale-census', 'Invalid census data; rerun sublime-loop bb-census')
        if data.get('env_key') == key:
            return classpath, key, {row['ns']: row for row in data['namespaces'] if row.get('ns')}
        if not auto:
            raise CensusError('stale-census', 'Census environment changed; rerun sublime-loop bb-census')

    # Recover the classpath if the checked out project has lost the census cache.
    path = cache / 'route-classpath.json'
    inputs = digest(deps, aliases, BB_SCHEMA)
    with suppress(FileNotFoundError, ValueError, TypeError):
        saved_inputs, classpath = json.loads(path.read_text())
        if saved_inputs == inputs and isinstance(classpath, str):
            return classpath, environment_key(root, deps, aliases, version, classpath), {}
    try:
        classpath = read_classpath(root, aliases, None)
    except CensusError as exc:
        raise CensusError(exc.cause, f'Could not resolve classpath: {exc}') from exc
    write_atomic(path, json.dumps([inputs, classpath]))
    return classpath, environment_key(root, deps, aliases, version, classpath), {}


# INTENT: LOOP-BB-SHRINK-043
def verified_namespaces(root, cache, key, version):
    try:
        verified = json.loads(verified_path(root, key).read_text())
        names = verified['namespaces']
        verified_at = datetime.fromisoformat(verified['at'].replace('Z', '+00:00'))
        if (verified['root'] != str(root.resolve()) or verified['env_key'] != key
                or verified['bb_version'] != version or not isinstance(names, list)
                or not names or not all(isinstance(ns, str) and ns for ns in names)
                or verified_at.tzinfo is None):
            raise ValueError('invalid verified record')
    except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError):
        raise CensusError('not-verified', 'No valid verified list for this project and environment. '
                          'Run sublime-loop parity.') from None
    dropped = set()
    with suppress(FileNotFoundError), (cache / 'dropped.jsonl').open() as log:
        for line in log:
            event = json.loads(line)
            if (event['env_key'] == key and
                    datetime.fromisoformat(event['at'].replace('Z', '+00:00')) >= verified_at):
                dropped.add(event['ns'])
    return set(names), dropped


def check_command(root, cache, aliases, names, *, require_pin=False, auto=False):
    binary, version = pinned_bb(root, cache, require_pin=require_pin or auto)
    deps = (root / 'deps.edn').read_bytes()
    classpath, env_key, rows = checkout_classpath(root, cache, deps, aliases, version, auto)
    verified, dropped = verified_namespaces(root, cache, env_key, version) if auto else ((), ())
    for name in names:
        ns = name.partition('/')[0]
        row = rows.get(ns)
        if auto:
            if ns in dropped:
                raise CensusError('dropped', f'{ns}: dropped after a babashka failure')
            if ns in verified:
                continue
        elif row and row['loads']:
            continue
        reason = 'not verified' if auto else 'absent from the census'
        if row and not row['loads']:
            reason = f"{row['cause']}: {row['detail']}"
        raise CensusError('not-verified' if auto else 'not-a-candidate', f'{ns}: {reason}')
    config = cache / 'empty-bb.edn'
    if not config.is_file() or config.read_text() != '{}\n':
        write_atomic(config, '{}\n')
    return runner_command(binary, cache, classpath), version, env_key


def runner_command(binary, cache, classpath):
    library_bb = Path(__file__).resolve().parent.parent / 'bb'
    return [str(Path(binary).absolute()), '--config', str(cache / 'empty-bb.edn'),
            '--classpath', os.pathsep.join((str(library_bb), classpath)), '-m', 'kaocha-sublime-bb.runner']


def run_check(command, root, names, budget, output, *, new_session=True):
    with tempfile.TemporaryDirectory() as directory:
        result = Path(directory) / 'result.json'
        process = subprocess.Popen([*command, '--result-file', str(result), *names], cwd=root,
                                   start_new_session=new_session, stdin=subprocess.DEVNULL,
                                   stdout=output, stderr=subprocess.STDOUT)
        try:
            process.wait(timeout=budget)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            with suppress(ProcessLookupError):
                if new_session:
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            process.wait()
            if isinstance(exc, KeyboardInterrupt):
                raise
            raise CensusError('timeout', f'babashka check exceeded {budget:g} seconds') from exc
        if not result.is_file():
            raise CensusError('crash', f'babashka exited without a result (exit {process.returncode})')
        receipt = json.loads(result.read_text())
        if not isinstance(receipt, dict) or receipt.get('status') not in ('pass', 'fail', 'unknown'):
            raise CensusError('crash', 'babashka wrote an invalid result')
        # INTENT: LOOP-BB-EXIT-063
        expected = {'pass': 0, 'fail': 1, 'unknown': 2}[receipt['status']]
        if process.returncode != expected:
            raise CensusError('crash', 'babashka exit disagrees with result')
        if expected == 0:
            counts = receipt.get('counts') or {}
            if (receipt.get('test-evidence-complete') is not True or
                    not counts.get('tests') or not counts.get('assertions') or
                    counts.get('fail') != 0 or counts.get('error') != 0):
                raise CensusError('crash', 'babashka pass lacks complete test evidence')
        resolved_root = Path(os.path.realpath(root))
        for failure in receipt.get('failures', ()):
            file = failure.get('file')
            if file and os.path.isabs(file):
                with suppress(ValueError):
                    relative = str(Path(os.path.realpath(file)).relative_to(resolved_root))
                    line = failure.get('line')
                    failure.update(file=relative, at=relative if line is None else f'{relative}:{line}')
        return {key: receipt[key] for key in ('status', 'stage', 'cause', 'error', 'counts',
                                              'failures', 'failures-omitted', 'tests',
                                              'test-evidence', 'test-evidence-complete') if key in receipt}


# INTENT: LOOP-BB-SHRINK-043
def record_fallback(path, receipt, cause, detail):
    if path:
        event = {key: receipt[key] for key in ('root', 'checks', 'env_key')}
        with suppress(OSError):
            Path(path).write_text(json.dumps(dict(event, cause=cause, detail=detail)))


def note_jvm(args, resolve_root):
    try:
        root = resolve_root(args.root, Path.cwd())
        cache = root / '.dev-loop/bb'
        if cache.is_symlink():
            return 0
        event = json.loads(Path(args.fallback_file).read_text())
        receipt = json.load(sys.stdin) if args.receipt == '-' else json.loads(Path(args.receipt).read_text())
        if (receipt.get('schema') == 'dev-loop.v1' and receipt.get('root') == event['root'] == str(root)
                and receipt.get('checks') == event['checks'] and receipt.get('stage') == 'probe'
                and receipt.get('status') == 'pass' and receipt.get('exit') == 0 and receipt.get('path')):
            namespaces = sorted({name.partition('/')[0] for name in event['checks']})
            row = dict(env_key=event['env_key'], reason='bb-fallback', at=datetime.now(timezone.utc).isoformat(),
                       cause=event['cause'], detail=event['detail'])
            rows = ''.join(json.dumps(dict(row, ns=ns)) + '\n' for ns in namespaces)
            with (cache / 'dropped.jsonl').open('ab', buffering=0) as log:
                log.write(rows.encode())
            for ns in namespaces:
                print(f'test-focus: dropped {ns} from babashka (bb-fallback)', file=sys.stderr)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, AttributeError) as exc:
        print(f'test-focus: could not record babashka fallback: {exc}', file=sys.stderr)
    return 0


def jvm_only_flag(args):
    for flag, supplied in (('--perf', args.perf), ('--repeat', args.repeat is not None),
                           ('--repair-stale', args.repair_stale), ('--fail-on-leak', args.fail_on_leak),
                           ('--env', args.env)):
        if supplied:
            return flag
    return None


# INTENT: LOOP-BB-LAZY-047
def jvm_route(reason):
    record_route_reason(reason)
    print(f'test-focus: JVM: {reason}', file=sys.stderr, flush=True)
    return 75


def check(args, resolve_root, default_aliases, valid_target, render_failures):
    started = time.monotonic()
    if flag := jvm_only_flag(args):
        return jvm_route(flag)
    names = [name for arg in args.names for name in arg.split(',') if name]
    receipt = dict(schema='dev-loop.v1', root=None, status='unknown', checks=names,
                   counts={'tests': 0, 'assertions': 0, 'pass': 0, 'fail': 0, 'error': 0, 'pending': 0},
                   failures=[], runtime='bb', authority=False, bb_version=None, env_key=None,
                   verification_complete=False, proof_pending=['final candidate required gates'])
    receipt['failures-omitted'] = 0
    auto = args.runtime == 'auto'
    decision = cache = output = running = None
    with ExitStack() as resources:
        try:
            root = resolve_root(args.root, Path.cwd())
            receipt['root'] = str(root)
            state = root / '.dev-loop'
            # A session record may be stale. Leave liveness unknown when one exists
            # so the memory estimate counts only checks with no recorded runner.
            try:
                (state / 'session.json').lstat()
            except FileNotFoundError:
                running = False
            except OSError:
                pass
            candidate_cache = state / 'bb'
            if candidate_cache.is_symlink():
                raise CensusError('cache-path', 'The bb cache must be separate from JVM receipts')
            candidate_cache.mkdir(parents=True, exist_ok=True)
            cache = candidate_cache
            if args.runtime not in ('bb', 'auto') or args.refresh or args.classpath_file is not None:
                raise CensusError('usage', 'bb-check requires --runtime bb or auto and accepts no census flags')
            if not names or not all(map(valid_target, names)):
                raise CensusError('usage', 'bb-check requires valid namespace or namespace/var targets')
            aliases = default_aliases(root) if args.aliases is None else args.aliases
            if auto:
                ensure_census(root, cache, aliases)
            command, version, env_key = check_command(root, cache, aliases, names, require_pin=True, auto=auto)
            output = resources.enter_context(tempfile.TemporaryFile())
            receipt.update(bb_version=version, env_key=env_key)
            decision = time.monotonic()
            receipt.update(run_check(command, root, names, args.timeout or 30, output))
            if auto and (receipt['status'] == 'unknown' or receipt['counts']['error']):
                detail = next((f['actual'] for f in receipt['failures'] if f['kind'] == 'error'), None)
                cause = receipt.get('cause') or receipt.get('stage') or 'run'
                raise CensusError(cause, detail or receipt.get('error') or 'babashka runtime error')
        except Exception as exc:
            if auto:
                reason = str(exc) or type(exc).__name__
                if decision is not None:
                    reason = reason.splitlines()[0][:600]
                    record_fallback(args.fallback_file, receipt, getattr(exc, 'cause', 'bb-check'), reason)
                    reason = f'babashka failed ({reason})'
                return jvm_route(reason)
            receipt.update(stage='run' if decision else 'route', cause=getattr(exc, 'cause', 'bb-check'),
                           error=str(exc))
        wall = time.monotonic() - started
        receipt.update(wall_s=round(wall, 4), decision_s=round((decision or time.monotonic()) - started, 4))
        if cache:
            try:
                receipt['path'] = str(cache / 'last-result.json')
                write_atomic(cache / 'last-result.json', json.dumps(receipt, indent=2) + '\n')
            except OSError as exc:
                if auto:
                    record_fallback(args.fallback_file, receipt, 'receipt', str(exc))
                    return jvm_route(f'could not save babashka receipt: {exc}')
                receipt.pop('path')
                receipt.update(status='unknown', stage='receipt', error=str(exc))
        print(f'test-focus: babashka {wall:.2f} s (not authoritative: the JVM decides merges)',
              file=sys.stderr, flush=True)
        print(json.dumps(receipt), flush=True)
        if output is not None:
            output.seek(0)
            shutil.copyfileobj(output, sys.stderr.buffer)
        sys.stderr.write(render_failures(receipt))
    record_bb(receipt, auto, running)
    return {'pass': 0, 'fail': 1, 'unknown': 2}[receipt['status']]
